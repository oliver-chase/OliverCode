"""One story's build, land and close within a drain, and the stops that end it."""

from __future__ import annotations

import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from lib import agent_loop, drain_io, failure_log, figures, gitfiles, gh_budget, local_config, owner_queue, placement, run_scope, spend_record, standard
from lib.drain_io import FINDING, HELD, REFUSED, NotTheStorys
from lib.story_state import Story, move

sys.path.insert(0, str(local_config.OC_ROOT / "skills" / "audit" / "scripts"))
import audit  # noqa: E402
import findings  # noqa: E402

def is_audit(issue: dict) -> bool:
    """An audit story: its title starts with Audit and it names the audit skill."""
    return (issue.get("title") or "").lower().startswith("audit") and "audit skill" in (issue.get("body") or "").lower()


def audit_gaps(led: dict, unread: dict) -> str:
    """What an audit could not take, each with its reason: unread files, findings the record refused and ids no checker judged."""
    rows = [f"- unread {f}: {why}" for f, why in unread.items()]
    rows += [f"- unsaved finding: {i['reason']}. Kept whole in the record: {i['finding']}" for i in led.get("unsaved", [])]
    rows += [f"- unjudged {f['id']}: no checker gave it a verdict" for f in led["findings"] if not f.get("verdict")]
    return "\n".join(["Audit gaps:", *rows]) if rows else ""


IDLE = "Drain stopped for the owner:"  # how the comment on a story whose rounds changed nothing starts
POLICY = "Stopped by the policy"  # how the comment, and so the stopped row, of a story a policy ask stopped starts
SAVED = "Builder stopped without landing, and its work is kept on branch"  # how the comment on a story with saved partial work starts
WAYS_OUT = "Your commit was refused. Fix it in this round by undoing the skip or `|| true` the refusal names, or by restoring the file it names to the version it was checked against."  # the builder's one second round
NO_RUN_OUTPUT = f"Your report has {standard.NO_RUN_OUTPUT}. Run the story's own tests and paste the real output on such a line, and for a removed name paste the output of a search that finds no trace of it on another."
UNPROVEN = "Your report was not accepted. For each scenario below, run it now and paste the real output on a line starting `Run output:`."
AGAIN = "Your last build of this story stopped, and this is its one more round in this run. Fix what stopped it. The stop:"  # the brief of a stopped story's one retry
FOUND = re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*)?Found:(?:\*\*)?\s*(.*)$", re.I)  # a builder's line naming a problem outside its story, or the heading of a list of them
NOT_DONE = re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*)?Not done:(?:\*\*)?(?!\**\s*none\b)\s*(.+)$", re.M | re.I)  # a builder's line naming a scenario its commit does not meet
NOT_PASSED = "the fresh reader did not pass the"  # in the comment of a no-commit stop on an unproven report, so a later commit on it is read before it lands
BLOCKED = re.compile(r"^Blocked: (.+)$", re.M)  # the line a builder ends its report with when one file or command stops it
STOP_LIMIT = 10  # different stories stopped, with none landed, before the run ends
STOPS_REACHED = f"{STOP_LIMIT} stories stopped and none landed."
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
    with SPEND_LOCK:
        spend_record.read_spend(record, state["counted"])
        if record["cap"] and record["spent"] >= record["cap"]:
            first = "capped" not in state
            state["capped"] = f"{spend_record.CAP_REACHED} ${record['spent']:.2f} of ${record['cap']:.2f} ({figures.PRICE_NOTE})."
            if first:
                say(f"No new story starts. {state['capped']}")
    return state.get("capped", "")


def blamed(state: dict) -> list[int]:
    """The stories this drain stopped that count against it: not one a usage limit, a failing base or a gone command stopped."""
    return [n for n, stop in state["stops"].items()
            if n in state.get("carried", ()) or not (stop.reason == "usage-limit" or any(n in state.get(key, ()) for key in ("base", "gone")))]


def limited(state: dict) -> list[int]:
    """The stories this run stopped at the usage limit."""
    return [n for n, stop in state["stops"].items() if stop.reason == "usage-limit" and n not in state.get("carried", ())]


def stops_out(state: dict, say=print) -> str:
    """The sentence that says STOP_LIMIT different stories stopped and none landed, else "". The first call that finds it so says it."""
    if state["closed"] or len([n for n in blamed(state) if n not in state.get("carried", ())]) < STOP_LIMIT:  # a story an earlier drain of the run carried is not this one's
        return ""
    if not state.get("stops_told"):
        state["stops_told"] = True
        say(f"No new story starts. {STOPS_REACHED}")
    return STOPS_REACHED


def limit_stop(state: dict) -> str:
    """The notification's sentence for a drain that stopped at a usage limit, with the reset when one was read. It promises no restart."""
    resets = f", which resets {local_config.local_time(state['reset'], '%b %-d at %-I:%M %p %Z')}" if "reset" in state else ""
    return f"Drain stopped at the Claude usage limit{resets}."


class CloseRefused(RuntimeError):
    """complete_story.py refused the close of a landed story. The story stays open with the gate's message on it."""


class CloseWaits(CloseRefused):
    """GitHub's write limit stopped the close of a landed story. Nothing is commented or logged: the story waits in io.waiting for the limit's end."""

    def __init__(self, reason: str, held: tuple):
        super().__init__(reason)
        self.held = held  # (worktree, why, stage), what the later close needs


def land_and_close(io, worktree: Path, n: int) -> tuple[bool, str]:
    """The sequence after a passing builder: land the worktree's new commits, or accept an earlier landing when the worktree has none, then close through complete_story.py with no model call; returns (landed, why or the blocker).
    New commits land first, so an older commit on main that names the story never stands in for them, and a refused close comments the gate's message and raises CloseRefused."""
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


def finish(io, worktree: Path, n: int, why: str, stage: str = "landed", was: str = "landing") -> None:
    """Close a landed story, or with stage "met" one whose report a reader passed, through the move to closed, which closes through complete_story.py and accepts a commit on the engine branch as well as the default branch.
    WAS is the state it moves from. A refused close comments the gate's message, logs its one stopped row and raises CloseRefused."""
    held = (worktree, why, stage)
    reason = move(Story(io, n, was), "closed", "the drain", held=held)
    if not reason:
        return
    if gh_budget.is_limit(reason):  # a story that landed is not a failure of the story: it closes when the limit ends
        raise CloseWaits(reason, held)
    code, repeat = "close-refused", False
    if "installed checkout" in reason:
        code = "environment"
        if blocker := io.checkout_blocker():  # an update that changed nothing means an edit: ask the owner once and name the file
            reason, repeat, io.checkout_held = blocker, getattr(io, "checkout_held", False), True  # a repeat adds no second "left open" line
    if not repeat:
        move(Story(io, n, was), "stopped", "the drain", code, "none", f"Close refused: {reason}", f"Close refused by complete_story.py: {reason}")  # the row's text is the reason status shows
    # no notification: the gate's message stays in the comment and the stopped row
    raise CloseRefused(reason)


def close_held(io, state: dict, say=print) -> None:
    """Close the landed stories the write limit held, in the order they landed, once the limit's time has passed. The first refusal by the limit stops the pass."""
    for n, (worktree, why, stage) in list(io.waiting.items()):
        if gh_budget.blocked_until("rest"):
            return
        try:
            finish(io, worktree, n, why, stage, "close-waits")
        except CloseWaits:
            return
        except CloseRefused as exc:  # finish has commented, logged the refusal and ended the claim
            say(f"Left open #{n}: {exc}")
        else:
            state["closed"].append(n)
            placement.remove_landed(worktree)
        del io.waiting[n]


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


def found_in(report: str) -> list[str]:
    """Each problem a report names: the text of a `Found:` line, or each bullet under a `Found:` line with no text, with the lines a bullet wraps onto."""
    out, listing = [], False
    for line in report.splitlines():
        if head := FOUND.match(line):
            text = head[1]
            listing = not text.strip()
        elif not listing or not line.strip():
            continue
        elif bullet := re.match(r"\s*[-*]\s+(.+)", line):
            text = bullet[1]
        elif line[0].isspace() and out:
            out[-1] += " " + line
            continue
        else:
            listing = False
            continue
        if text.strip() and not re.match(r"none\b", text, re.I):
            out.append(text)
    return [" ".join(text.split()) for text in out]


def save_found(report: str, repo: str, n: int) -> None:
    """Put each problem a builder's report names on the findings list with its repo and story; a list that cannot be written goes to the failure log and the story goes on."""
    for text in found_in(report or ""):
        try:
            owner_queue.save_found(text, repo=repo, story=n)
        except Exception as exc:  # noqa: BLE001 -- a finding that cannot be saved never stops the story
            failure_log.record("found", f"story {n} found, not saved ({exc}): {text}", repo)


def work_story(io, issue: dict, state: dict, queue) -> tuple[bool | None, int]:
    """Drive one story to landed, restarting a crashed or timed-out builder once on the same worktree. Returns (closed, tokens used here). A story that did not land is left open with its card on Backlog, and the claim is released on every exit. Each builder takes one story, so no commit carries two stories' work.
    The builder's slot ends at its commit: the story is handed to `queue`, the landing queue, closed comes back None and the claim stays until the queue settles it."""
    n, handed = issue["number"], False
    try:
        closed, used = _work_story(io, issue, state, queue)  # a story that did not land has made its own move to stopped
        handed = closed is None
        return closed, used
    except NotTheStorys as exc:
        put_back(io, state, n, exc)
        return False, 0
    except CloseWaits as exc:
        move(Story(io, n, "landing"), "close-waits", "the drain", held=exc.held)
        handed = True  # the claim stays until the close settles, so no other session takes a landed story
        return False, 0
    except CloseRefused:  # a refused close leaves the story with the gate's message and its one stopped row
        return False, 0
    finally:
        if not handed and n in io.claimed_at and n not in state.get("again", {}) and not run_scope.stopped():  # a stop that ended the claim released it, a stopped drain has released its claims already, and the drain settles a retry's claim
            io.release(n)


def put_back(io, state: dict, n: int, exc: NotTheStorys) -> None:
    """Record a story whose failed validation it did not cause, comment the reason and the line and put the story on Backlog. No builder restarts for it, and this run does not take it again."""
    state.setdefault(exc.key, {})[n] = str(exc)
    io.keep_open(n, "not-the-story", "builder", f"Drain stopped: {exc.cause}, so this story counts no failure. Line: {exc}")


def held_comment(worktree: Path, finding: str, earlier: str = "") -> str:
    """The one comment a held story gets: that nothing was pushed, where the branch is kept, and the finding itself. An earlier finding
    goes ahead of FINDING, so the next build reads back only the latest."""
    before = f"\n\nEarlier finding:\n{earlier[:2000]}" if earlier else ""
    return f"{HELD}, so nothing was pushed. The branch is kept in {worktree} and the story goes to Backlog.{before}{FINDING}{finding[:2000]}"


def policy_stop_comment(stop: dict) -> str:
    """The one comment a policy-stopped story gets: the rule and gate, the last finding, the file it named and the one next action."""
    return (f"{POLICY}, so drain starts no restart: {stop['rule']} answered this builder's commit with ask, and a headless session cannot answer it.\n"
            f"- Gate: {stop['gate'] or 'none'}\n"
            f"- Last finding: {stop['finding'] or 'none'}\n"
            f"- File: {stop['file'] or 'none named'}\n"
            f"- Command: {stop.get('command') or 'none logged'}\n"
            "- Next: run the diagnosing-bugs loop on the gate's finding, then return this story to Ready.")


def policy_stopped(io, n: int, worktree: Path) -> bool:
    """True when a policy ask stopped the builder, after commenting why and queuing the owner: the ask answers a headless builder with no one to answer it, so a restart would hit the same ask.
    A builder that got past its ask and committed is not stopped by it."""
    if io.commits(worktree) > 0:
        return False
    if stop := io.policy_stop(n, worktree):
        io.keep_open(n, "policy-ask", "owner", policy_stop_comment(stop), stop)
        return True
    return False


def usage_stop(io, n: int, state: dict, out: dict) -> bool:
    """Park story n in Backlog on a usage limit and tell the drain to start no builder before the latest reset any session named."""
    if "reset" in out:
        state["reset"] = max(out["reset"], state.get("reset", 0))
    stopped = io.keep_open(n, "usage-limit", "limit", f"Drain stopped: {out['reason']}")
    drain_io.announce(limit_stop(state))
    return stopped


def struggling_stop(io, n: int, worktree: Path, note: str, plain: str, reason: str) -> bool:
    """Stop a story that is struggling (spending too much, held twice by the reader, out of turns twice, stuck or at the hard backstop): save what the builder left uncommitted and name the files, else comment `plain`.
    It queues no owner item, since none of these stops is an owner decision: the comment holds the finding and the run's settle pass judges it. REASON is the stop's, unless saved work makes it saved-work."""
    saved = io.save_work(worktree, n)
    comment = f"{SAVED} story/{n} on this computer, which no drain lands by itself.\n- Stop reason: {note}\n- Files changed: {', '.join(saved)}" if saved else plain
    return io.keep_open(n, "saved-work" if saved else reason, "reader", comment)  # its card waits in Backlog for the drain's end to settle


def _work_story(io, issue: dict, state: dict, queue) -> tuple[bool | None, int]:
    n, tokens, note = issue["number"], 0, ""
    lead = io.landed_lead(issue)
    if lead:  # the work landed under another story, so a fresh build would repeat it on main; the owner decides
        return io.keep_open(n, "not-the-story", "builder", f"Not built: commit {lead[0][:12]} ({lead[1]}) on the default branch changed this story's files, so its work most likely landed under that story. The owner decides whether this story closes."), 0
    unlanded = io.pending(n)
    if not unlanded and issue.get("state_reason") != "reopened":  # an earlier run's commit counts too, unless a reopen asks for more work
        io.claim_start.pop(n, None)
    if not unlanded and io.landed(n):  # its commit is on the default branch and no unlanded work waits in its worktree, so it closes through the script and no builder starts
        finish(io, io.repo, n, "already on the default branch")
        return True, 0
    if io.validation() is None:  # no builder starts in a repo that nothing can validate
        return io.keep_open(n, "no-validation", "none", f"Drain blocked: {agent_loop.NO_VALIDATION}"), 0
    try:
        worktree = io.worktree(n)
    except RuntimeError as exc:
        return io.keep_open(n, "environment", "none", f"Drain blocked: the worktree was not created: {exc}"), 0
    if is_audit(issue):  # the one audit command runs every step, and the report comes from its record
        session = f"story-{n}"
        try:
            path = findings.ledger_path(str(worktree))
            led = findings.load(path) if path.exists() else {}
            unread = {}
            audit.limit.clear()
            if not (led and "report" in led["steps"] and led["coordinator"] == session and issue.get("state_reason") != "reopened"):  # a finished report whose record did not land is not read again
                path, led, unread = audit.run(str(worktree), session, story=n, stop=lambda: at_cap(state) or ("the end time was reached" if past_end(io, state) else ""),
                                              everything="--pending --all" in (issue.get("body") or ""))
                audit.file_findings(str(worktree), str(path), session, n)
                led = findings.load(path)
            gaps = audit_gaps(led, unread)
            left = [s for s in audit.route_steps(led["route"]) if s not in led["steps"] and s != "report"]
            if audit.limit:
                return usage_stop(io, n, state, {**audit.limit, "reason": f"{agent_loop.USAGE_LIMIT_REASON}, so the audit stopped. Missing: {', '.join(left) or 'none'}\n\n{gaps}".strip()}), 0
            if left:
                why = "the spending cap was reached" if at_cap(state) else "the end time was reached" if past_end(io, state) else "no reader could finish"
                return io.keep_open(n, "end-or-cap", "none", f"Drain stopped: the audit did not run every step, because {why}. Missing: {', '.join(left)}. Run the story again.\n\n{gaps}".strip()), 0
            report, unfinished = findings.report_full(led, session, str(worktree), unattended=True)
            if not unfinished:
                if "report" not in led["steps"]:
                    findings._record_step(led, session, "report")
                    findings.save(path, led)
                audit.close(session)
        except (audit.Refused, findings.Refused) as exc:
            if audit.limit:
                return usage_stop(io, n, state, {**audit.limit, "reason": f"{agent_loop.USAGE_LIMIT_REASON}, so the audit stopped: {exc}"}), 0
            return io.keep_open(n, "environment", "none", f"Drain blocked: the audit could not finish: {exc}"), 0
        io.comment(n, f"{audit.steps_line(led['steps'], led['route'])}\n\n{report}" + (f"\n\n{gaps}" if gaps else ""))
        note = "The runner ran every audit step and posted the report on the story. Commit docs/AUDITED.txt by path and nothing else, and reply with a line starting `Run output:`."
    fix = state.get("fix", {}).pop(n, "")  # the drain's brief for a stopped story's one retry, which the builder's round starts from
    asked, turn_stops = False, 0
    tries, fixed, note = 0, bool(fix), "\n\n".join(t for t in (fix, note) if t)  # one restart, and only after a crash or a timeout, and one fix round after a refusal
    while tries < 2:
        restart, tries = tries, tries + 1
        if restart and (over := "end time" if past_end(io, state) else "spending cap" if at_cap(state) else ""):  # the work stays in the worktree, where a later run's builder finds it
            return io.keep_open(n, "end-or-cap", "builder", f"Drain stopped: the {over} was reached, so the builder was not restarted. Last reason: {note}"), tokens
        if restart and limited(state):  # another session met the usage limit, so this story counts no failure either
            return io.keep_open(n, "usage-limit", "limit", f"Drain stopped: {agent_loop.USAGE_LIMIT_REASON} in another session, so the builder was not restarted. Last reason: {note}"), tokens
        state["sessions"] += 1
        out = io.build(issue, worktree, note)
        tokens += out.get("tokens", 0)
        save_found(out.get("summary", ""), io.slug, n)
        if out.get("stopped"):  # the board closed or moved the story, so its card stays as it is and its work is kept on its branch
            io.comment(n, f"Builder stopped: its story was closed or moved on the board. The card is left as it is. Saved to story/{n}: {', '.join(io.save_work(worktree, n)) or 'nothing'}.")
            return False, tokens
        if out.get("no_commit") and not io.policy_stop(n, worktree) and io.pending(n):  # saved partial work is the branch's newest commit, and the builder found it complete: one empty commit names the story so the landing queue validates and gates it
            gitfiles.run(worktree, "commit", "-q", "--allow-empty", "--no-verify", "-m", f"{issue['title']} (#{n})")
            queue(issue, worktree)
            return None, tokens
        if out.get("no_commit") and not io.policy_stop(n, worktree):  # the work may already be met, so a fresh reader judges the report
            report = out.get("summary", "").strip()
            verdict = io.read_report(issue, worktree, report)
            if verdict["verdict"] == "pass":
                try:
                    finish(io, worktree, n, report, stage="met", was="checking")
                except CloseRefused:  # a rebuild would meet the same refusal, so it waits in Backlog
                    io.set_card(n, {"status": "Backlog"})
                    state["tokens"] += tokens
                    raise
                return True, tokens
            if verdict["verdict"] == "findings":
                if not fixed:
                    fixed, tries, note = True, restart, f"{UNPROVEN}\n\n{verdict['text'][:2000]}"
                    continue
                return io.keep_open(n, "end-or-cap", "reader", f"{IDLE} its builder left no commit on the branch, and {NOT_PASSED} report as proof that the work is already met.\n\n"
                                   f"Unproven:\n{verdict['text'][:2000]}\n\nThe builder's report:\n{report[:2000] or 'none'}"), tokens
            out = ({**verdict, "done": False, "reason": f"{agent_loop.USAGE_LIMIT_REASON}: {verdict['text']}"} if verdict.get("usage_limit")
                   else {"done": False, "reader_failed": verdict["text"]})
        if out.get("held"):  # a second findings verdict splits the story and starts no third fix session
            held = held_comment(worktree, out["held"], out.get("earlier", ""))
            return struggling_stop(io, n, worktree, out["reason"], held, "reader-held"), tokens
        if out.get("reader_failed"):  # no finding, so the comment never starts with HELD, and no builder restarts
            return io.keep_open(n, "end-or-cap", "builder", f"Drain stopped: reader failed, so nothing was pushed. The branch is kept in {worktree} and the story goes to Backlog. {out['reader_failed']}"), tokens
        if out.get("refused") and not fixed:  # the first refusal goes back to the builder, which keeps the story In Progress
            word, _, text = out["refused"].partition("\n\n")  # the gate names the check that refused
            fixed, tries, note = True, restart, f"{WAYS_OUT if word == 'weakened-test' else AGAIN}\n\n{text}"
            continue
        if out.get("refused"):  # the landing would refuse the commit, so it parks as a refused landing does and no reader was paid
            return io.keep_open(n, "refused-landing", "reader", f"Drain blocked: Landing failed: {REFUSED} {out['refused']}"), tokens
        if out.get("usage_limit"):  # the story goes to Backlog, and the drain starts no new builder
            return usage_stop(io, n, state, out), tokens
        if out.get("fatal"):  # a reason a restart cannot fix blocks the story and starts no new session
            return io.keep_open(n, "environment", "none", f"Drain blocked: {out['reason']}"), tokens
        if out["done"]:
            if io.commits(worktree) > 0:  # the slot ends at the commit, and the landing queue validates and lands it
                unmet = NOT_DONE.findall(out.get("summary", ""))
                comments, unread = io.own_comments(n)
                if unmet or unread or any(NOT_PASSED in str(c.get("body")) for c in comments):  # a builder that says it is unfinished, a story stopped as unproven, or comments that could not be read, gets a reader first
                    try:
                        found = io.unmet(issue, worktree, unmet)
                    except drain_io.ReaderFailed as exc:  # no builder is sent again for a reader that failed
                        if exc.verdict.get("usage_limit"):
                            return usage_stop(io, n, state, {**exc.verdict, "reason": f"{agent_loop.USAGE_LIMIT_REASON}: {exc}"}), tokens
                        return io.keep_open(n, "end-or-cap", "reader", f"Drain blocked: the reader of its commit gave no verdict.\n\n{str(exc)[:2000]}"), tokens
                    if found:
                        if not fixed:  # the reader's first finding on a commit goes back to the builder once
                            fixed, tries, note = True, restart, f"{AGAIN}\n\n{found[:2000]}"
                            continue
                        named = "\n".join(f"Not done: {u}" for u in unmet)
                        return io.keep_open(n, "end-or-cap", "reader", f"{IDLE} its commit was not queued, since {NOT_PASSED} commit against every scenario.\n\n"
                                            f"Unproven:\n{found[:2000]}\n\n{named}".rstrip()), tokens
                queue(issue, worktree)
                return None, tokens
            if not re.search(r"^\s*(?:[-*]\s+)?(?:\*\*)?Run output:", out.get("summary", ""), re.M):  # ask once, and never send a report with no run output on
                if not asked:
                    asked, tries, note = True, restart, NO_RUN_OUTPUT
                    continue
                return io.keep_open(n, "end-or-cap", "reader", f"Drain blocked: the builder's report has no line starting `Run output:` after it was asked once.\n\nThe builder's report:\n{out.get('summary', '').strip()[:2000] or 'none'}"), tokens
            try:
                closed, note = land_and_close(io, worktree, n)
            except CloseRefused:  # work_story ends the story and logs no second row, so the tokens are counted here
                state["tokens"] += tokens
                raise
            if closed:
                return True, tokens
        else:
            note = out["reason"]
            if out.get("max_turns") and not io.commits(worktree):
                turn_stops += 1
                if turn_stops == 2:  # a story too large for one builder is split once, not resumed again
                    note = f"The builder ran out of turns twice without a commit, so the story needs a split. {note}"
                    return struggling_stop(io, n, worktree, note, f"Drain stopped: {note}", "end-or-cap"), tokens
        if out.get("idle"):  # no later drain rebuilds a story whose rounds changed nothing: a reader judges it and no owner line is queued
            return io.keep_open(n, "idle", "reader", f"{IDLE} {note}\n\nThe builder's last reply:\n{out.get('summary', '').strip()[:2000] or 'none'}"), tokens
        if policy_stopped(io, n, worktree):
            return False, tokens
        said = f"{note}\n{out.get('summary', '')}"
        if (not out["done"] and not (out.get("stuck") or out.get("capped") or out.get("timed_out") or out.get("max_turns")) and io.commits(worktree) > 0
                and len(BLOCKED.findall(said)) == 1 and io.checked(issue, worktree)):  # validated, its named checks and a fresh reader passed: it lands through the gates and the owner gets the blocked remainder
            io.file_remainder(n, said[said.index("Blocked: "):][:2000])
            queue(issue, worktree)
            return None, tokens
        if out["done"]:  # a failed landing is neither a crash nor a timeout
            report = f"\n\nThe builder's last report:\n{out.get('summary', '').strip()[:2000] or 'none'}"  # it may say why the story is unfinished
            state.setdefault("again", {})[n] = f"{AGAIN}\n\n{note}{report}"  # only a builder that committed nothing lands here, and the drain may build it once more
            return io.keep_open(n, "end-or-cap", "builder", f"Drain blocked: {note}{report}"), tokens
        if out.get("timed_out"):  # a third timeout: the work is saved, the card waits in Backlog and the drain's end settles the story
            state.setdefault("stuck", {})[n] = time.time()
            drain_io.announce(f"Stuck: {drain_io.story_words(n)} timed out three times, so it stopped. Its work is saved on its branch and its card is in Backlog.")
        if out.get("repeated_validation"):  # the stronger round failed the same way: a second reviewer judges it, and the owner is asked only if that verdict is owner
            state.setdefault("stuck", {})[n] = time.time()
        if out.get("stuck") or out.get("capped"):  # the loop's stuck check or the backstop decided the story stops; the stopped row takes this comment as its reason
            return struggling_stop(io, n, worktree, note, f"Drain stopped: {note}", "end-or-cap"), tokens
    saved = io.save_work(worktree, n)
    if saved:  # the one comment names where the work is, so a split starts from it
        return io.keep_open(n, "saved-work", "reader", f"{SAVED} story/{n} on this computer, which no drain lands by itself.\n- Stop reason: {note}\n- Files changed: {', '.join(saved)}"), tokens
    return io.keep_open(n, "crashed", "builder", f"Drain blocked: the builder crashed or timed out again after its one restart. Last reason: {note} Worktree: {worktree}"), tokens


def land_batch(io, batch: list[tuple[dict, Path]], say=print) -> list[tuple[dict, str, str]]:
    """Validate and land the committed stories of one batch: two or more first stack and pass one quick validation, and a batch that fails it lands each story on its own, so only the failing one fails.
    Returns (issue, "closed" | "failed" | "refused" | "blameless" | "waits", note) per story, where a blameless story's note is the NotTheStorys that says why and a waiting story's note is the CloseWaits held tuple (worktree, why, stage)."""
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
