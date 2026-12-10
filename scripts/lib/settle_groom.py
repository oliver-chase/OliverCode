"""The backlog groom of a heads down run (#1667), split out of settle_stopped.py. `groom` runs once before a run's first drain and once more when a repo's
open stories have grown by a quarter. A groom less than a day old is skipped unless the backlog has grown, and each groom reads only the stories that changed (#2600). One fresh reviewer reads the repo's own open stories and the board sweep's findings and proposes operations: a move
between P1 and P2, a blocker added or a completed one removed, or an exact duplicate closed as not planned. `groom` writes only those, after reading each
story and its claim again, and queues every other question.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path

from lib import agent_loop, cmd_dispatch, cmd_drain, drain_io, failure_log, gh_budget, intake, local_config, repo_name_guard
from lib.open_issues import priority
from lib.settle_stopped import card_check, frozen, has_security_label, others, read_open, unsafe, write_body


GROOM_BRIEF = ("You are the groomer of one repo's open backlog stories, read once while a heads down run starts or its backlog grows. You get the stories the "
               "repo's own people wrote and the board sweep's findings, and you may read and search the repo. Change nothing. Propose only these operations, "
               "one per line, each after its name, then `|`, then the reason:\n"
               "MOVE: #N to P1 or P2 | a move between P1 and P2 so the run builds in a sound order\n"
               "BLOCK: #N by #M | N must wait for M, which is open and in this repo\n"
               "UNBLOCK: #N from #M | M is closed as completed and N still names it\n"
               "DUPLICATE: #N of #M | every scenario, Files area path and Removes tests, Removes assertions, Creates and Renames line of N already stands word for word in M\n"
               "ASK: #N | the question only the owner can answer | the option you recommend, for any other merge or cut, a change to or from P0, or the "
               "removal of an open blocker\n"
               "Reply with `VERDICT: groom` on the first line when you propose any operation, or `VERDICT: nothing` when none is needed, then the lines. "
               "Write nothing else: no story body and no other text is read.\n\nThe stories:\n{task}\n\nThe board sweep's findings:\n{tail}")
GROOM_SESSION = "headsdown-groom"  # the reviewer's session, whose cost counts toward the repo's spending (#1667)
GROW = 1.25  # the open stories grow by this share before one more groom runs in the run (#1667)
DAY = 24 * 3600  # a groom this recent holds, unless the backlog has grown by a quarter (#2600)
SWEEP = Path(local_config.OC_ROOT) / "skills" / "backlog" / "scripts" / "check_board_hygiene.py"
# close-gate reads every closed-as-not-planned story, 77 of the sweep's 111 seconds (#2600), and drift reads the board again. A groom only moves,
# blocks and closes open stories, which these three dimensions cover.
SWEEP_DIMENSIONS = ("fields", "duplicates", "groom")
GROOM_OPS = re.compile(r"^[ \t>*_-]*(MOVE|BLOCK|UNBLOCK|DUPLICATE|ASK)[ \t*_]*:[ \t*_]*(.*?)[ \t*_]*$", re.I | re.M)
GROOM_ARGS = {"MOVE": re.compile(r"#(\d+) to (P\d)\b"), "BLOCK": re.compile(r"#(\d+) by #(\d+)\b"), "UNBLOCK": re.compile(r"#(\d+) from #(\d+)\b"),
              "DUPLICATE": re.compile(r"#(\d+) of #(\d+)\b"), "ASK": re.compile(r"#(\d+)\b")}
STEP = re.compile(r"^\s*(?:Given|When|Then|And|But|Examples|\|)")  # the lines a scenario holds under its title


def sweep_findings(repo: dict) -> list[str] | None:
    """The board sweep's findings for the repo, one line each, [] when it is clean, or None when it did not run. The sweep runs as its own process, since
    its helpers exit on a failed read (#1667)."""
    config = Path(repo["path"]) / "docs" / "backlog-config.json"
    dimensions = [flag for name in SWEEP_DIMENSIONS for flag in ("--dimension", name)]
    try:
        ran = subprocess.run([sys.executable, str(SWEEP), "--config", str(config), *dimensions], capture_output=True, text=True, timeout=900)
    except (OSError, subprocess.SubprocessError):
        return None
    if ran.returncode == 0:
        return []
    if ran.returncode == 1 and "finding(s)" in ran.stdout:
        return [line.strip()[2:] for line in ran.stdout.splitlines() if line.startswith("  - ")]
    return None


def record_path() -> Path:
    """Where each repo's last groom is kept: its count, when it ran and what it read of each story (#2600)."""
    return failure_log.home() / "headsdown" / "groomed.json"


def recorded(slug: str) -> dict:
    """The last groom of the repo's backlog, from an earlier run, or {} when none is recorded."""
    return failure_log.read_json(record_path()).get(slug, {})


def digest(issue: dict) -> str:
    """The part of a story the reviewer reads, its title, card and body, so a change to any of them makes it read again (#2600)."""
    return hashlib.sha256(json.dumps([issue.get("title"), issue.get("status"), issue.get("body")]).encode()).hexdigest()


def groom_ops(text: str) -> list[dict] | None:
    """The operations of a groomer's reply in order, or None when it gives no verdict. A line is `OP: args | reason`, and ASK is `ASK: #N | question |
    recommended`. A line that does not parse is skipped, and nothing else in the reply is read."""
    if not agent_loop.verdict_line(text, r"verdict (?:groom|nothing)")[0]:
        return None
    ops = []
    for name, rest in GROOM_OPS.findall(text):
        name, (head, _, tail) = name.upper(), rest.partition("|")
        found = GROOM_ARGS[name].match(head.strip())
        if not found:
            continue
        args = [int(value) if value.isdigit() else value for value in found.groups()]
        if name == "ASK":
            question, _, recommend = tail.partition("|")
            if question.strip() and recommend.strip():
                ops.append({"op": name, "args": args, "question": question.strip(), "reason": recommend.strip()})
        else:
            ops.append({"op": name, "args": args, "reason": tail.strip()})
    return ops


def blocker_edit(body: str, slug: str, drop: int = 0, add: int = 0) -> tuple[str, str, str]:
    """The body with its Blocked by line's same-repo `#drop` taken out and `#add` put in, as (body, old value, new value). ('', '', '') when no such line
    holds a story number or `none`. shortcut: a line keeps its story numbers only, so prose after a number is dropped; upgrade when a groom must keep it."""
    line = intake.BLOCKED_BY.search(body)
    if not line:
        return "", "", ""
    old = line.group(1).strip()
    refs = list(intake.ISSUE_REF.finditer(old))

    def same(ref) -> bool:
        return ref.group(1).lower() in ("", slug.lower())
    if not refs and not old.lower().startswith("none"):
        return "", "", ""
    kept = [ref.group(0) for ref in refs if not (same(ref) and int(ref.group(2)) == drop)]
    if add and add not in {int(ref.group(2)) for ref in refs if same(ref)}:
        kept.append(f"#{add}")
    new = ", ".join(kept) + "." if kept else "none."
    return body[:line.start(1)] + new + body[line.end(1):], old, new


def depends(fresh: dict, start: int, target: int, slug: str) -> bool:
    """True when story `start` waits on `target` through the open stories' Blocked by lines."""
    seen, todo = set(), [start]
    while todo:
        number = todo.pop()
        if number == target:
            return True
        if number in seen or number not in fresh:
            continue
        seen.add(number)
        todo += intake.named_blockers(fresh[number].get("body") or "", slug)
    return False


def same_work(dup: str, kept: str) -> bool:
    """True when every scenario, Files area path and Removes tests, Creates and Renames line of `dup` already stands word for word in `kept` (#1667)."""
    lines = dup.replace("\r\n", "\n").splitlines()  # each scenario as one text: its title line and the Given, When, Then and And lines under it
    steps = []
    for i, line in enumerate(lines):
        if re.match(r"\s*Scenario(?: Outline)?:", line):
            block = [line]
            for step in lines[i + 1:]:
                if not STEP.match(step):  # shortcut: an Examples table is compared as its rows, and a scenario's steps end at the first other line
                    break
                block.append(step)
            steps.append(" ".join(" ".join(block).split()))
    if not steps or not all(step in " ".join(kept.split()) for step in steps):
        return False
    if set(intake.files_area(dup)) - set(intake.files_area(kept)):
        return False
    dup_parts, kept_parts = frozen(dup), frozen(kept)
    return all(set(dup_parts[name]) <= set(kept_parts[name]) for name in ("Removes tests", "Removes assertions", "Renames", "Creates"))


def groomable(io, issue: dict, snapshot: str | None) -> str:
    """Why a groom may not write to the story now, or ''. `snapshot` is its body when the reviewer read it, which the groom checks again before each write."""
    if why := card_check(io, issue):
        return why
    if cmd_drain.is_epic(issue):
        return "it is an epic"
    if snapshot is None or (issue.get("body") or "") != snapshot:
        return "it changed since it was read"
    return io.claimed(issue)


def ask(io, repo: dict, n: int, question: str, recommend: str) -> str:
    """Queue the owner's question about story n with the groom's recommendation, and change nothing else (#1667)."""
    if why := unsafe(f"{question} {recommend}", repo):
        return f"Not asked about #{n}, since {why}."
    drain_io.queue(io, "groom", n, f"Story #{n} needs your decision: {question}", recommend=recommend, waits=f"#{n}")
    return f"Asked the owner about #{n}: {question}"


def groom_move(io, repo: dict, fresh: dict, snapshot: dict, n: int, target: str, reason: str) -> str:
    issue = fresh.get(n)
    if issue is None:
        return f"Not moved: #{n} is not open."
    if why := groomable(io, issue, snapshot.get(n)):
        return f"#{n} is left alone, since {why}."
    current, body = priority(issue), issue.get("body") or ""
    if "P0" in (current, target):
        return ask(io, repo, n, f"Should #{n} move from {current or 'no priority'} to {target}?", reason)
    if current not in ("P1", "P2") or target not in ("P1", "P2") or current == target:
        return f"Not moved: #{n} is {current or 'unset'}, and a move is only between P1 and P2."
    new = re.sub(r"(?im)^(\s*(?:\*\*)?Priority:?(?:\*\*)?\s*)P[0-9]\b", rf"\g<1>{target}", body, count=1)
    if new == body:
        return f"Not moved: #{n} has no Priority line in its body."
    if not write_body(io, n, new):
        return f"GitHub refused #{n}'s body, so its priority is unchanged."
    io.set_card(n, {"priority": target})  # the body line and the card change together
    repo.setdefault("changes", []).append({"story": n, "field": "Priority", "old": current, "new": target})
    return f"Moved #{n} from {current} to {target}."


def groom_block(io, repo: dict, fresh: dict, snapshot: dict, n: int, m: int) -> str:
    issue = fresh.get(n)
    if issue is None or m not in fresh or n == m:
        return f"Not blocked: #{n} and #{m} must both be open."
    if why := groomable(io, issue, snapshot.get(n)):
        return f"#{n} is left alone, since {why}."
    if depends(fresh, m, n, io.slug):
        return f"Not blocked: #{n} would wait on #{m} in a cycle."
    body, old, new = blocker_edit(issue.get("body") or "", io.slug, add=m)
    if not body or new == old:
        return f"Not blocked: #{n} has no Blocked by line to add #{m} to."
    if not write_body(io, n, body):
        return f"GitHub refused #{n}'s body, so nothing changed."
    repo.setdefault("changes", []).append({"story": n, "field": "Blocked by", "old": old, "new": new})
    return f"#{n} now waits on #{m}."


def groom_unblock(io, repo: dict, fresh: dict, snapshot: dict, n: int, m: int, reason: str) -> str:
    issue = fresh.get(n)
    if issue is None:
        return f"Not unblocked: #{n} is not open."
    if why := groomable(io, issue, snapshot.get(n)):
        return f"#{n} is left alone, since {why}."
    if m in fresh:
        return ask(io, repo, n, f"Should #{n} stop waiting for #{m}, which is still open?", reason)
    state = io.gh(["api", f"repos/{io.slug}/issues/{m}", "--jq", ".state_reason"])
    if state.returncode or state.stdout.strip() != "completed":
        return ask(io, repo, n, f"Should #{n} stop waiting for #{m}, which is not closed as completed?", reason)
    body, old, new = blocker_edit(issue.get("body") or "", io.slug, drop=m)
    if not body or m not in intake.named_blockers(issue.get("body") or "", io.slug):
        return f"Not unblocked: #{n} does not name #{m}."
    if not write_body(io, n, body):
        return f"GitHub refused #{n}'s body, so nothing changed."
    repo.setdefault("changes", []).append({"story": n, "field": "Blocked by", "old": old, "new": new})
    return f"#{n} no longer waits on #{m}, which is closed as completed."


def groom_duplicate(io, repo: dict, fresh: dict, snapshot: dict, n: int, m: int, reason: str) -> str:
    """Close #n as a duplicate of #m when every part of it already stands in #m, no label or higher priority bars it and every story that waits on #n can
    be repointed to #m first (#1667). Anything else is the owner's question."""
    issue, kept = fresh.get(n), fresh.get(m)
    if issue is None or kept is None or n == m:
        return f"Not closed: #{n} and #{m} must both be open."
    if why := groomable(io, issue, snapshot.get(n)):
        return f"#{n} is left alone, since {why}."
    question = f"Should #{n} close as a duplicate of #{m}?"
    pn, pm = priority(issue), priority(kept)
    if has_security_label(issue) or not (pn and pm) or pn == "P0" or int(pn[1:]) < int(pm[1:]):  # no higher priority than the story it joins
        return ask(io, repo, n, question, reason)
    if n in intake.named_blockers(kept.get("body") or "", io.slug) or not same_work(issue.get("body") or "", kept.get("body") or ""):
        return ask(io, repo, n, question, reason)
    edits = {}
    for x in sorted(x for x in fresh if x != n and n in intake.named_blockers(fresh[x].get("body") or "", io.slug)):
        if why := groomable(io, fresh[x], snapshot.get(x)):
            return ask(io, repo, n, f"{question} #{x} waits on it and cannot be repointed, since {why}.", reason)
        body, old, new = blocker_edit(fresh[x].get("body") or "", io.slug, drop=n, add=m)
        if not body:
            return ask(io, repo, n, f"{question} #{x} waits on it and its Blocked by line cannot be repointed.", reason)
        edits[x] = (body, old, new)
    for x, (body, old, new) in edits.items():  # every waiting story is repointed before the close
        if not write_body(io, x, body):
            return f"GitHub refused #{x}'s body, so #{n} stays open."
        repo.setdefault("changes", []).append({"story": x, "field": "Blocked by", "old": old, "new": new})
    closed = io.write(["api", "-X", "PATCH", f"repos/{io.slug}/issues/{n}", "-f", "state=closed", "-f", "state_reason=not_planned"])
    if closed.returncode:
        return f"GitHub refused to close #{n}, so it stays open."
    text = (f"Closed as a duplicate by the heads down run's backlog groom: every scenario, Files area path and Removes tests, Creates and Renames line of "
            f"this story already stands word for word in #{m}, which keeps the work.")
    io.comment(n, text)
    io.set_card(n, {"status": "Complete"})
    repo.setdefault("changes", []).extend([{"story": n, "field": "State", "old": "open", "new": "closed as not planned"},
                                           {"story": n, "field": "Status", "old": issue.get("status"), "new": "Complete"}])
    return f"Closed #{n} as a duplicate of #{m}."


def groom(repo: dict, io, may_review, review=agent_loop.review, sweep=sweep_findings, say=print) -> bool:
    """Groom the repo's open stories once when the run starts, and once more when their number has grown by a quarter (#1667). One fresh reviewer, never
    below Sonnet, reads the repo's own stories and the board sweep's findings, and proposes operations. Each is read again and its claim checked before it
    is written, and a reply with no verdict or a secret changes nothing; another repo's name in it is replaced by "another repo" first (#2554). `may_review` is asked before the reviewer starts. Where
    OliverCode may write nothing, one line says why, no reviewer starts and a later call tries again (#1744). Returns True when the reviewer was asked,
    which the growth groom counts as the run's one."""
    if gh_budget.refusal() or (issues := read_open(io)) is None:
        return False
    if (changed := pending(repo, io, issues, may_review, say)) is None:
        return False
    snapshot = {n: issue.get("body") or "" for n, issue in issues.items()}
    findings = sweep(repo)
    if findings is None:
        tail = "The board sweep did not run."
    else:
        tail = "\n".join(f"- {line}" for line in findings) or "The board sweep found nothing."
    stories = [f"Story #{n}: {issue.get('title', '')}\n"
               f"Card: {issue.get('status') or 'none'}\n{issue.get('body') or ''}"
               for n, issue in sorted(changed.items())]
    task = f"Repo: {io.slug}\n\n" + "\n\n".join(stories)
    # the reviewer's cost counts toward this repo's spending
    agent_loop.STORY_SLUG[GROOM_SESSION] = io.slug
    reply = review(task, io.repo, GROOM_SESSION, tail, say=lambda *_: None, brief=GROOM_BRIEF,
                   attempts=1, model_name=agent_loop.READER)
    # another repo's name is replaced before the reply is read
    reply["text"] = repo_name_guard.scrub(reply["text"], others(repo))
    ops = None if reply["verdict"] == "none" else groom_ops(reply["text"])
    if ops is None:
        say(f"The backlog groom of {io.slug} gave no verdict, so nothing changed.")
        return True
    remember(io, repo["groom"])  # a reply with no verdict leaves no record, so it is read again
    if why := unsafe(reply["text"], repo):
        say(f"The backlog groom of {io.slug} is not applied, since {why}.")
        return True
    changes = len(repo.get("changes", []))
    apply_ops(io, repo, ops, snapshot, say)
    if len(repo.get("changes", [])) > changes:
        io.send_cards()  # the next drain reads the board, so the cards are sent before it starts
    return True


def skip(state: dict, slug: str, why: str, say) -> None:
    """Keep why the backlog was not groomed, for the run report, and say it."""
    state["skipped"] = why
    say(f"The backlog of {slug} was not groomed: {why}.")


def due(state: dict, slug: str, count: int, say) -> bool | None:
    """None when the backlog is skipped now, else whether it has grown by a quarter.
    A groom less than a day old holds unless it has grown, and only one growth groom
    runs in a run."""
    fresh = "count" in state and time.time() - state["at"] < DAY
    grew = fresh and count > state["count"] and count >= state["count"] * GROW
    if state.get("grown") or (fresh and not grew):
        when = local_config.local_time(state["at"], "%H:%M %Z")
        why = ("it was groomed once more already in this run" if state.get("grown") else
               f"it was groomed at {when}, less than a day ago, and has not grown by a quarter")
        skip(state, slug, why, say)
        return None
    return grew


def pending(repo: dict, io, issues: dict, may_review, say) -> dict | None:
    """The stories the reviewer reads now, or None when no groom runs. The run's state is
    set once the reviewer may start, so a first groom without a budget is not spent
    and a restart reads the last groom back."""
    state = repo.setdefault("groom", {})
    count = sum(1 for issue in issues.values() if not cmd_drain.is_epic(issue))
    if not state:  # a restart: the last groom of this backlog is read back from disk
        state.update(recorded(io.slug))
    if (grew := due(state, io.slug, count, say)) is None:
        return None
    if why := io.write_refusal():
        say(f"The backlog of {io.slug} is not groomed: {why}.")
        return None
    stories = {n: issue for n, issue in issues.items() if not cmd_drain.is_epic(issue) and cmd_dispatch.own_people(issue)}
    if not stories:
        return None
    changed = {n: issue for n, issue in stories.items()
               if state.get("read", {}).get(str(n)) != digest(issue)}
    if not changed:
        when = local_config.local_time(state["at"], "%H:%M %Z")
        skip(state, io.slug, f"none of its {len(stories)} stories changed since the groom at "
             f"{when}", say)
        return None
    if not may_review():
        return None
    state.update(count=count, at=time.time(), read={str(n): digest(issue) for n, issue in stories.items()})
    state.pop("skipped", None)
    if grew:
        state["grown"] = True
    return changed


def remember(io, state: dict) -> None:
    """Keep what the groom read and when, so a restart does not read the whole backlog again."""
    grooms = failure_log.read_json(record_path())
    grooms[io.slug] = {key: state[key] for key in ("count", "at", "read")}
    failure_log.write_private(record_path(), json.dumps(grooms))


def apply_ops(io, repo: dict, ops: list[dict], snapshot: dict, say) -> None:
    """Apply the reviewer's operations in order, reading the board again before each one."""
    for op in ops:
        if (fresh := read_open(io)) is None:
            say(f"The backlog groom of {io.slug} stopped: the board could not be read.")
            break
        n = op["args"][0]
        if op["op"] == "ASK":
            say(ask(io, repo, n, op["question"], op["reason"]))
        elif op["op"] == "MOVE":
            say(groom_move(io, repo, fresh, snapshot, n, op["args"][1], op["reason"]))
        elif op["op"] == "BLOCK":
            say(groom_block(io, repo, fresh, snapshot, n, op["args"][1]))
        elif op["op"] == "UNBLOCK":
            say(groom_unblock(io, repo, fresh, snapshot, n, op["args"][1], op["reason"]))
        else:
            say(groom_duplicate(io, repo, fresh, snapshot, n, op["args"][1], op["reason"]))
