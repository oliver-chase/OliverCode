"""A second reviewer judges the stories a heads down run's drains stopped (#1655).

Between drains the run calls `settle`. Each story a drain of the run stopped and left in Backlog or Ready gets one fresh reader (`agent_loop.review`)
with its own brief, once in the run, and its recommended option and reason are commented on the story, which marks it judged. No reviewer reads a story
that is owner-gated, held by an open blocker, claimed or written by an outside account, and none starts once the story or the run has no spend left. A
reply with no verdict, or one that holds a secret or another repo's name, writes nothing to GitHub, and the run record says so. A question only the
owner can answer, which every policy ask is, joins the owner queue under `settle:OWNER/NAME#N`, and a judged story that stops again queues one line
under `settle-again:OWNER/NAME#N`. The one change to a story is Status Ready for a `retry` verdict that names what changed since the stop, never for a
story whose stop only the owner may lift. A body, a label and a Blocked by line are never changed.
"""

from __future__ import annotations

import re

from lib import agent_loop, cmd_dispatch, cmd_drain, cmd_owner, cmd_status, gh_budget, intake, repo_name_guard, usage_sessions
from lib.fleet_name_check import fleet_names
from lib.open_issues import owner_gated

FIELD_CHARS = 600  # the most of one line of a reply that is posted or queued
FIELD = re.compile(r"^[ \t>*_-]*(RECOMMENDED|REASON|CHANGED|CATEGORY|QUESTION)[ \t*_]*:[ \t*_]*(.*?)[ \t*_]*$", re.I | re.M)
NO_CHANGE = re.compile(r"(?:none|nothing|no changes?|n/?a)\b|-*$", re.I)
JUDGE_BRIEF = ("You are a second reviewer of one backlog story that a heads down run stopped without landing it. You get the story, the comments of the repo's own "
               "people and why it stopped, and you may read and search the repo to settle a point they leave open. Change nothing. Recommend one next step. The verdict "
               "is `retry` only when something changed since the stop that lets a new build pass, and you name that change. It is `owner` when the next step needs a "
               "release, a permission, spending, deleting, a public change, an account change or a write outside the repos in scope. It is `leave` in every other case. "
               "Reply with these lines, each on one line:\n"
               "VERDICT: retry, owner or leave\n"
               "RECOMMENDED: the one option you recommend\n"
               "REASON: why you recommend it\n"
               "CHANGED: for retry only, what changed since the stop\n"
               "CATEGORY: for owner only, one of release, permission, spending, deleting, public change, account change or outside write\n"
               "QUESTION: for owner only, the question only the owner can answer\n"
               + agent_loop.VERDICT_FIRST + "\n\nThe story:\n{task}\n\nWhy it stopped, oldest first:\n{tail}")


def stopped_stories(repo: dict, since: float) -> dict[int, list[dict]]:
    """The stopped rows a drain wrote for each story of the repo since the run started, oldest first, by story number.
    shortcut: a `dispatch` of a story during the run writes the same rows and counts too; tell them apart once a row names its run."""
    found: dict[int, list[dict]] = {}
    for row in intake.run_rows():
        story = re.fullmatch(r"story-(\d+)", str(row.get("story")))
        if (story and row.get("stage") == "stopped" and usage_sessions.runner(row) == "drain" and cmd_status._epoch(row.get("at")) >= int(since)
                and (row["slug"] == repo["slug"] if row.get("slug") else row.get("repo") == repo["name"])):
            found.setdefault(int(story[1]), []).append(row)
    return found


def read_open(io) -> dict[int, dict] | None:
    """The open stories by number, with the board read live, or None when they cannot be read."""
    io.reread = True
    issues = io.list_open()
    return None if issues is None else {i["number"]: i for i in issues}


def left_alone(io, issue: dict, still_open: set[int]) -> str:
    """Why no reviewer reads the story and nothing is written to it now, or ''."""
    if issue.get("status") not in ("Backlog", "Ready"):
        return "its card is in neither Backlog nor Ready"
    if not cmd_dispatch.own_people(issue):
        return cmd_dispatch.OUTSIDER
    if owner_gated(issue):
        return "it is owner-gated"
    if held := io.blockers(issue, still_open):
        return f"it is blocked by open {', '.join(f'#{n}' for n in held)}"
    return io.claimed(issue)


def parse(text: str) -> dict | None:
    """The verdict and the lines of a reviewer's reply, or None when it gives no verdict or lacks a line that its verdict needs."""
    word = agent_loop.verdict_line(text, r"verdict (?:retry|owner|leave)")[0]
    if not word:
        return None
    found = {"verdict": word.split()[1]}
    for name, value in FIELD.findall(text):
        found.setdefault(name.lower(), value[:FIELD_CHARS])
    needed = ("recommended", "reason", *(("category", "question") if found["verdict"] == "owner" else ()))
    return found if all(found.get(name) for name in needed) else None


def unsafe(text: str, repo: dict) -> str:
    """Why a reply may not be posted or queued, or '': the commit gate's secret patterns, the owner queue's secret check and the repo name check, which
    leaves out the story's own repo."""
    if cmd_owner._SECRET.search(text) or any(shape.search(text) for shape in cmd_status._secret_shapes()):
        return "it holds a secret"
    own = {repo["name"].lower(), repo["slug"].rsplit("/", 1)[-1].lower()}
    if repo_name_guard.refusal(text, [name for name in fleet_names() if name not in own]):
        return "it names a private repo"
    return ""


def never_lifted(slug: str, n: int, policy: bool, comments: list[dict]) -> str:
    """Why only the owner may move this stopped story, or ''. An owner label and an open Blocked by line are `left_alone`'s."""
    if policy:
        return "a policy ask stopped it"
    if any(i["status"] == "open" and str(i.get("key", "")).endswith(f":{slug}#{n}") for i in cmd_owner.items()):
        return "a question for the owner is open"
    bodies = [body for body in (c.get("body") or "" for c in comments) if not body.startswith(cmd_drain.JUDGED)]
    if any(cmd_drain.SAVED in body for body in bodies):
        return "partial work is saved on its branch"
    if any(f"{cmd_drain.REFUSED} weakened-test" in body for body in bodies):
        return "its landing was refused for a weakened test"
    return ""


def queue(io, kind: str, n: int, step: str, **extra) -> None:
    """One open owner-queue line for story n under the key of `kind`."""
    key = f"{kind}:{io.slug}#{n}"
    if not any(i["status"] == "open" and i.get("key") == key for i in cmd_owner.items()):
        cmd_owner.add(io.agent, step, extra={"key": key, "story": n, **extra})


def act(repo: dict, io, n: int, rows: list[dict], comments: list[dict], reply: dict) -> tuple[str, bool]:
    """Comment the judgement on story n, then queue the owner's question or return the card to Ready as it calls for.
    Returns (the outcome the run record keeps, True when the comment was posted or queued)."""
    found = None if reply["verdict"] == "none" else parse(reply["text"])
    if not found:
        return "no verdict", False
    if why := unsafe(reply["text"], repo):
        return f"not posted, since {why}", False
    issues = read_open(io)  # the review took minutes, so the claim, the labels and the card are read again before writing
    if issues is None or n not in issues:
        return "not posted, since the story could not be read again or is closed", False
    if why := left_alone(io, issues[n], set(issues)):
        return f"not posted, since {why}", False
    policy = any(str(row.get("reason", "")).startswith(cmd_drain.POLICY) for row in rows)
    ask = policy or found["verdict"] == "owner"
    lifted = never_lifted(io.slug, n, policy, comments)
    changed = found.get("changed", "")
    retry = found["verdict"] == "retry" and not NO_CHANGE.match(changed) and not lifted
    lines = [f"{cmd_drain.JUDGED}, after a heads down run stopped this story. Verdict: {found['verdict']}.", "",
             f"> Recommended: {found['recommended']}", f"> Reason: {found['reason']}"]
    if found["verdict"] == "owner":
        lines += [f"> Category: {found['category']}", f"> Question: {found['question']}"]
    if retry:
        lines += [f"> Changed since the stop: {changed}", "", "It goes back to Ready once in this run, because of that change."]
    elif ask:
        lines += ["", "The question waits for the owner in `olivercode owner list`, and the card stays where it is."]
    elif found["verdict"] == "retry":
        lines += ["", f"The card stays where it is, since {lifted or 'the reply names no change since the stop'}."]
    if io.comment(n, "\n".join(lines)) is False:
        return "not posted, since GitHub refused the comment", False
    if ask:
        category = "permission" if policy else found["category"]
        question = found.get("question") or "Will you allow what the policy asked about, or change the story?"
        held = [i for i, issue in sorted(issues.items()) if n in io.blockers(issue, set(issues))]
        also = f" It holds {', '.join(f'#{i}' for i in held)}." if held else ""
        queue(io, "settle", n, f"Story #{n} waits on your answer ({category}): {question}{also}", category=category,
              recommend=found["recommended"], waits=", ".join(f"#{i}" for i in [n, *held]))
    if retry:
        io.set_card(n, {"status": "Ready"})
        if (old := issues[n]["status"]) != "Ready":
            repo.setdefault("changes", []).append({"story": n, "field": "Status", "old": old, "new": "Ready"})
    return "retry" if retry else "owner" if ask else "leave", True


def settle(record: dict, repo: dict, io, may_review, review=agent_loop.review, say=print) -> list[int]:
    """Judge each story the run's drains stopped in one repo and has not recorded, and return the numbers put back on Ready. `may_review` is asked before
    each reviewer and says whether the run has the time and money for one. `repo` is the run record's entry: `seen` holds the time of each story's last
    recorded stop, and `judgements` the one try each story gets in the run."""
    seen, judgements = repo.setdefault("seen", {}), repo.setdefault("judgements", {})
    stops = {n: rows for n, rows in stopped_stories(repo, record["start"]).items() if seen.get(str(n)) != rows[-1].get("at")}
    if not stops or gh_budget.refusal():
        return []
    io.send_cards()  # the drain only queued where it put each card
    issues = read_open(io)
    if issues is None:
        return []
    returned, limited = [], False
    for n, rows in sorted(stops.items()):
        key, session = str(n), f"story-{n}"
        if gh_budget.refusal():
            break
        if n not in issues:  # closed since it stopped
            seen[key] = rows[-1].get("at")
            continue
        comments, unread = io.own_comments(n)
        if unread:
            continue
        if judgements.get(key, {}).get("posted") or any((c.get("body") or "").startswith(cmd_drain.JUDGED) for c in comments):
            queue(io, "settle-again", n, f"Story #{n} was judged by a second reviewer and has stopped again, so its next step is yours.")
            seen[key] = rows[-1].get("at")
            continue
        if key in judgements:
            seen[key] = rows[-1].get("at")
            continue
        if limited or left_alone(io, issues[n], set(issues)) or not may_review():
            continue
        agent_loop.STORY_SLUG[session] = io.slug  # so the reviewer's cost counts toward this repo's story and the run's cap
        if agent_loop.logged_spend(session, io.slug) >= agent_loop.BACKSTOP:
            continue
        judgements[key], seen[key] = {"outcome": "no verdict", "posted": False}, rows[-1].get("at")
        task = (f"Story #{n}: {issues[n].get('title', '')}\nRepos in scope: {', '.join(r['slug'] for r in record['repos'])}\n\n"
                f"{issues[n].get('body') or ''}\n\n{cmd_dispatch.comment_section(comments)}")
        tail = "\n".join(f"- {row.get('at')}: {row.get('reason') or 'no reason recorded'}" for row in rows)
        # shortcut: review() logs the reply as the story's own review row, so a failed one drops the model step-up its last build earned; give it a row of its own once one is missed
        reply = review(task, io.repo, session, tail, say=lambda *_: None, brief=JUDGE_BRIEF, attempts=1)  # nothing it says is printed before it is checked
        limited = bool(reply.get("usage_limit"))
        outcome, posted = act(repo, io, n, rows, comments, reply)
        judgements[key] = {"outcome": outcome, "posted": posted}
        say(f"Judged #{n} in {io.slug}: {outcome}.")
        if outcome == "retry":
            returned.append(n)
    if returned:
        io.send_cards()  # the next drain reads the board, so the cards are sent before it starts
    return returned
