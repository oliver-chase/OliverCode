"""A second reviewer judges the stories a heads down run's drains stopped (#1655), and a rewrite it recommends is checked and applied (#1657); between drains the run calls `settle`, and each such story left in Backlog or Ready gets one fresh reader (`agent_loop.review`), once in the run.
No reviewer reads a story that is owner-gated, blocked, claimed or written by an outside account, a reply with no verdict or holding a secret writes nothing to GitHub, a `rewrite` replaces a body only when `loosened` passes and a second reviewer agrees, or when the owner answers yes to the body its question showed (`kept_answer`, #3698), and a `security` story's rewrite goes to the owner (see `settle`, `act`, `goal_check` and `split_stopped` for the rest)."""

from __future__ import annotations

import functools
import hashlib
import re
import tempfile
import time
from collections import Counter
from pathlib import Path

from lib import agent_loop, board_api, claims, drain_io, drain_story, failure_log, figures, gh_budget, gitfiles, intake, land_steps, owner_queue, repo_name_guard, spend_record
from lib.open_issues import owner_gated, priority
from lib.story_state import Story, close_lines, move

from check_story_format import check_body, suite_problems  # noqa: E402  the lib imports above put the backlog skill's scripts on the path

QUESTION_KEY = re.compile(r"(?:settle(?:-again)?|groom):(.+)#(\d+)")  # the owner-queue key of a question about one story, a groom's too (#1788)


def text_mark(issue: dict) -> str:
    """A digest of the story's title and body, which differs once either is edited."""
    return hashlib.sha256(f"{issue.get('title')}\n{issue.get('body')}".encode()).hexdigest()


def key_slug(item: dict) -> str:
    """The 'owner/repo' a question about one story names in its key, or '' for any other line."""
    key = QUESTION_KEY.fullmatch(str(item.get("key")))
    return key[1] if key else ""


FIELD_CHARS = 600  # the most of one line of a reply that is posted or queued
FIELD = re.compile(r"^[ \t>*_-]*(RECOMMENDED|REASON|CHANGED|CATEGORY|QUESTION|EVIDENCE|WAITS ON)[ \t*_]*:[ \t*_]*(.*?)[ \t*_]*$", re.I | re.M)
NO_CHANGE = re.compile(r"(?:none|nothing|no changes?|n/?a)\b|-*$", re.I)
NEW_BODY = re.compile(r"^[ \t>*_#-]*NEW BODY[ \t*_]*:[ \t*_]*$", re.I | re.M)
KEPT_LINES = ("Epic", "Blocked by", "Renames", "Creates")  # a rewrite keeps these lines, as it keeps the fields and the check below
FIELD_VALUE = re.compile(r"\b(Priority|Size|Work type):[ \t*]*(\w+)", re.I)
SCENARIO = re.compile(r"^\s*Scenario(?: Outline)?:\s*(.*?)\s*$", re.M)
OWNER_CATEGORIES = f"{', '.join(owner_queue.OWNER_DECISIONS[:-1])} or {owner_queue.OWNER_DECISIONS[-1]}"
JUDGE_BRIEF = ("You are a second reviewer of one backlog story that a heads down run stopped without landing it. You get the story, the comments of the repo's own "
               "people and why it stopped, and you may read and search the repo to settle a point they leave open. Change nothing. Recommend one next step. The verdict "
               "is `retry` only when something changed since the stop that lets a new build pass, and you name that change. It is `owner` when the next step needs a "
               "release, a permission, spending, deleting, a public change, an account change or a write outside the repos in scope. It is `rewrite` when a fault in "
               "the story itself stops a build and a new body fixes it while asking no less. A new body keeps the Epic, Blocked by, Priority, Size, Work type, "
               "and Renames lines and every Creates line, which it may add to, and the Check before landing section as they are, every scenario name and Files area path, "
               "with no expected file or drawing added to the Files area, and keeps the story's format. It is `leave` in every other case. Reply with these lines, each on one line:\n"
               "VERDICT: retry, rewrite, owner or leave\n"
               "RECOMMENDED: the one option you recommend\n"
               "REASON: why you recommend it\n"
               "CHANGED: for retry only, what changed since the stop\n"
               "WAITS ON: for leave only, the open story of this repo the story waits on, or none\n"
               f"CATEGORY: for owner only, one of {OWNER_CATEGORIES}\n"
               "QUESTION: for owner only, the question only the owner can answer\n"
               "NEW BODY: for rewrite only and last, this label alone on its line, then the whole new body to the end of your reply, with no fence around it\n"
               + agent_loop.VERDICT_FIRST + "\n\nThe story:\n{task}\n\nWhy it stopped, oldest first:\n{tail}")
CHECK_BRIEF = ("You are a second reviewer of a rewrite of a backlog story that a heads down run stopped without landing it. You get the story as it is, why it "
               "stopped, the first reviewer's reason and the new body, and you may read and search the repo. Change nothing. Agree only when the new body fixes "
               "the fault and asks no less than the old one: compare every scenario step, limit and task. Disagree when it adds a release, a permission, spending, "
               "deleting, a public change, an account change or a write outside the repos in scope. Reply with these lines, each on one line:\n"
               "VERDICT: agree or disagree\n"
               "REASON: why\n"
               f"CATEGORY: only when the new body adds one of these, one of {OWNER_CATEGORIES}\n"
               + agent_loop.VERDICT_FIRST + "\n\nThe story:\n{task}\n\n{tail}")
GOAL_BRIEF = ("You are a reviewer of one heads down run's stated goal, checked after the run ended. You get the goal and the open stories the repo's own people "
              "wrote, and the commits that landed during the run, and you may read and search the checkout. Change nothing. Judge whether the landed commits "
              "do what the goal asks: `met` when they do, `not met` when they do not, and `unknown` when the material cannot settle it. Reply with these lines, "
              "each on one line:\n"
              "VERDICT: met, not met or unknown\n"
              "EVIDENCE: the landed commit or open story that decides it, in one line\n"
              + agent_loop.VERDICT_FIRST + "\n\nThe goal and the open stories:\n{task}\n\nThe landed commits, newest first:\n{tail}")
SPLIT = "Split into smaller stories by the heads down run"  # how the comment on a story its builder split starts (#2042)
SPLIT_BATCH = 20  # the most scenarios one split story names (#2042)
PROGRESS = re.compile(r"\b(\d+) of (\d+) items\b")  # a builder's report of the items it finished out of all (#2042)
GHERKIN = re.compile(r"^```gherkin\n(.*?)^```", re.M | re.S)  # the fence a story's scenarios sit in (#2042)
FAULT = re.compile(r"Operation not permitted|triggers\.\w+ answered this builder's commit with \w+")  # what a stop says of the environment and not of its story


def shared_faults(stops: dict[int, list[dict]]) -> dict[str, list[int]]:
    """The stories whose newest stop names one environment fault, by fault, for each fault that two or more stories name. No reader can fix such a stop."""
    found: dict[str, list[int]] = {}
    for n, rows in stops.items():
        if rows and (hit := FAULT.search(rows[-1].get("reason") or "")):
            found.setdefault(hit[0], []).append(n)
    return {fault: sorted(ns) for fault, ns in found.items() if len(ns) > 1}


def stopped_stories(repo: dict, since: float) -> dict[int, list[dict]]:
    """The stopped rows a drain wrote for each story of the repo since the run started, oldest first, by story number.
    shortcut: a drain outside the run that stops the same story writes the same rows and counts too; tell them apart once a row names its run."""
    found: dict[int, list[dict]] = {}
    for row in agent_loop.run_log_rows():
        story = re.fullmatch(r"story-(\d+)", str(row.get("story")))
        if (story and row.get("stage") == "stopped" and intake.runner(row) == "drain"
                and figures.epoch(row.get("at")) >= int(since)
                and (row["slug"] == repo["slug"] if row.get("slug") else row.get("repo") == repo["name"])):
            found.setdefault(int(story[1]), []).append(row)
    return found

CAUSE_TOKENS = re.compile(r"\.git/(?:config|hooks)|operation not permitted|permission denied|read-only|cannot (?:write|read)|not logged in|credential|token|\blogs?\b", re.I)  # a path or credential a stop says it lacks


def causes(row: dict) -> set[tuple[str, str]]:
    """A stop's causes: its stop code with each token of CAUSE_TOKENS its reason names, or with none. Its free text counts for nothing else."""
    return {(row.get("code") or "", t.lower()) for t in CAUSE_TOKENS.findall(row.get("reason") or "")} or {(row.get("code") or "", "")}


def unedited(rows: list[dict], mark: str) -> list[dict]:
    """The stops made on the story's current text, since an edited story is built anew. shortcut: closing its gap story without an edit does not reset the count, so the owner edits the story, until a closed gap story is read."""
    return [r for r in rows if r.get("text") == mark]


def stalls(rows: list[dict]) -> int:
    """How many of a story's newest stops, oldest first in `rows`, added no new commit, changed file or cause to the stop before. A first stop is progress."""
    count = 0
    for before, row in reversed(list(zip(rows, rows[1:]))):
        if row.get("head") != before.get("head") or not set(row.get("files") or ()) <= set(before.get("files") or ()) or not causes(row) <= causes(before):
            break
        count += 1
    return count


def answers(repo: dict, since: float) -> dict[int, dict]:
    """The questions about the repo's stories that the owner answered since `since` and `repo` has not judged on, by story number (#1659)."""
    found = {}
    for item in owner_queue.items():
        key = QUESTION_KEY.fullmatch(str(item.get("key")))
        if (key and key[1] == repo["slug"] and item.get("answer")
                and item["id"] not in repo.get("answers", [])
                and figures.epoch(item.get("closed")) >= int(since)):
            found[int(key[2])] = item
    return found

def read_open(io) -> dict[int, dict] | None:
    """The open stories by number, with the board read live, or None when they cannot be read."""
    io.reread = True
    issues = io.list_open()
    return None if issues is None else {i["number"]: i for i in issues}

def card_check(io, issue: dict) -> str:
    """Why the story's card, its author or its owner gate bars it from a reviewer and from a write now, or ''."""
    if issue.get("status") not in ("Backlog", "Ready"):
        return "its card is in neither Backlog nor Ready"
    if not claims.own_people(issue):
        return claims.OUTSIDER
    if owner_gated(issue):
        return "it is owner-gated"
    return ""


def left_alone(io, issue: dict, still_open: set[int]) -> str:
    """Why no reviewer reads the story and nothing is written to it now, or ''."""
    if why := card_check(io, issue):
        return why
    if held := io.blockers(issue, still_open):
        return f"it is blocked by open {', '.join(f'#{n}' for n in held)}"
    return io.claimed(issue)

def fields(text: str) -> dict[str, str]:
    """The named lines of a reply, the first of each name."""
    found: dict[str, str] = {}
    for name, value in FIELD.findall(text):
        found.setdefault(name.lower(), value[:FIELD_CHARS])
    return found

def parse(text: str) -> dict | None:
    """The verdict, the lines and a rewrite's new body of a reviewer's reply, or None when it gives no verdict or lacks a part that its verdict needs."""
    head, *body = NEW_BODY.split(text, maxsplit=1)  # a line of the new body is never read as a line of the reply
    word = agent_loop.verdict_line(head, r"verdict (?:retry|rewrite|owner|leave)")[0]
    if not word:
        return None
    found = {"verdict": word.split()[1], **fields(head)}
    needed = ["recommended", "reason"]
    if found["verdict"] == "owner":
        needed += ["category", "question"]
    if found["verdict"] == "rewrite":
        found["body"] = "".join(body).replace("\r\n", "\n").strip()
        needed.append("body")
    return found if all(found.get(name) for name in needed) else None

def frozen(body: str) -> dict[str, list[str]]:
    """The parts of a story body that a rewrite may not change, by name."""
    parts = {name: [m.strip() for m in re.findall(rf"^[^\w\n]*{name}:[\s*:]*.*$", body, re.I | re.M)] for name in KEPT_LINES}
    values = [(name.capitalize(), value.upper()) for name, value in FIELD_VALUE.findall(body)]
    parts |= {name: [value for key, value in values if key == name] for name in ("Priority", "Size", "Work type")}
    parts["Priority"].append(priority({"body": body}))  # the drain also reads a Priority line with no colon
    parts["the Check before landing section"] = [re.split(r"^[^\w\n]*(?:Fit|Files area):", section, flags=re.M)[0].strip()
                                                 for section in claims.CHECK_SECTION.findall(body)]
    return parts

def problem_reason(problems: list) -> str:
    """Each failed part with its fix, as a refusal reason gives them to the owner."""
    return "; ".join(f"{part} ({fix})" for part, fix in problems)

def loosened(issue: dict, new: str, root) -> str:
    """Why the new body may not replace the story's, judged by code against the old one, or ''."""
    old = (issue.get("body") or "").replace("\r\n", "\n")
    was, now = frozen(old), frozen(new)
    if changed := [name for name in was if (Counter(was[name]) - Counter(now[name]) if name == "Creates" else was[name] != now[name])]:  # a rewrite may add a Creates line
        return f"the rewrite changes {', '.join(changed)}"
    if gone := Counter(SCENARIO.findall(old)) - Counter(SCENARIO.findall(new)):
        return f"the rewrite drops the scenario {', '.join(gone)}"
    if gone := set(intake.files_area(old)) - set(intake.files_area(new)):
        return f"the rewrite drops {', '.join(sorted(gone))} from the Files area"
    if added := [p for p in set(intake.files_area(new)) - set(intake.files_area(old)) if land_steps.expected_result(p) or land_steps.drawing(p)]:
        return f"the rewrite adds {', '.join(sorted(added))} to the Files area"
    if extra := new.count("another repo") - old.count("another repo"):  # a reviewer that copies a repos line leaves these placeholders for names the story never had (#3698)
        return f'the rewrite adds {extra} "another repo" placeholder(s), for repo names the story does not hold'
    problems = check_body(new, line_numbers=True, root=root, files=True, fit=True) + suite_problems(new)
    return f"the rewrite fails the format check: {problem_reason(problems)}" if problems else ""

def record_change(repo: dict, story: int, field: str, old, new) -> None:
    """Keep one write to a story for the run report."""
    repo.setdefault("changes", []).append({"story": story, "field": field, "old": old, "new": new})

def unsafe(text: str, repo: dict) -> str:
    """Why text may not be posted or queued, or '': the commit gate's secret patterns, the owner queue's secret check and the repo name check, which
    leaves out the story's own repo. A reviewer's reply is scrubbed first, so the name check reads what an owner's answer or a report names."""
    if owner_queue.holds_secret(text):
        return "it holds a secret"
    if repo_name_guard.refusal(text, repo_name_guard.others(repo["slug"])):
        return "it names a private repo"
    return ""

def never_lifted(slug: str, n: int, policy: bool, comments: list[dict]) -> str:
    """Why only the owner may move this stopped story, or ''. An owner label and an open Blocked by line are `left_alone`'s. The drain's own
    `policy-stop` line is no question the owner asked: a policy ask is held by `policy`, and any other stop it queued waits for this judgement."""
    if policy:
        return "a policy ask stopped it"
    if any(i["status"] == "open" and str(i.get("key", "")).endswith(f":{slug}#{n}") and not str(i["key"]).startswith("policy-stop:")
           for i in owner_queue.items()):
        return "a question for the owner is open"
    bodies = [body for body in (c.get("body") or "" for c in comments) if not body.startswith(drain_io.JUDGED)]
    if any(drain_story.SAVED in body for body in bodies):
        return "partial work is saved on its branch"
    return ""

def policy_asked(rows: list[dict]) -> bool:
    return any(str(row.get("reason", "")).startswith(drain_story.POLICY) for row in rows)

def has_security_label(issue: dict) -> bool:
    return any(str(l.get("name", "") if isinstance(l, dict) else l).lower() == "security" for l in issue.get("labels") or [])

def barred(issue: dict, lifted: str) -> dict:
    """The hold on a rewrite that no reviewer can lift, as `check_rewrite` returns it, or {}."""
    if has_security_label(issue):
        return {"held": "the story is labelled security", "category": "permission"}
    return {"held": lifted} if lifted else {}

def check_rewrite(repo: dict, io, issue: dict, found: dict, lifted: str, second) -> dict:
    """Whether the new body may replace the story's: `held` says why not, or is '', `reason` is the second reviewer's and `category` marks a hold that
    asks the owner. `second` starts that reviewer, and returns None when the run or the story has nothing left for one."""
    if hold := barred(issue, lifted) or ({"held": why} if (why := loosened(issue, found["body"], io.repo)) else {}):
        return hold
    reply = second(f"The first reviewer's reason: {found['reason']}\n\nThe new body:\n{found['body']}")
    if reply is None:
        return {"held": "no second reviewer started, since the run or the story has no time or money left for one"}
    word = "" if reply["verdict"] == "none" else agent_loop.verdict_line(reply["text"], r"verdict (?:agree|disagree)")[0]
    said = fields(reply["text"]) if word else {}
    if not said.get("reason"):
        return {"held": "the second reviewer gave no verdict", "category": "permission"}
    if why := unsafe(reply["text"], repo):
        return {"held": f"the second reviewer's reply is not posted, since {why}", "category": "permission"}
    added = said.get("category", "")
    added = "" if NO_CHANGE.match(added) else added
    if added or word != "verdict agree":  # only the bare word agrees, never one with a condition after it, and added owner scope is refused either way
        return {"held": "the second reviewer does not agree", "reason": said["reason"], "category": added or "permission"}
    return {"held": "", "reason": said["reason"]}

def act(repo: dict, io, story: dict, rows: list[dict], comments: list[dict], reply: dict, second, answer: str = "") -> tuple[str, bool]:
    """Comment the judgement on the story, as the reviewer read it, then queue the owner's question, replace the body or return the card to Ready as it calls for.
    `answer` is the owner's, which lifts a policy ask's hold and is quoted for the next builder; returns (the outcome the run record keeps, True when the comment was posted or queued)."""
    n = story["number"]
    found = None if reply["verdict"] == "none" else parse(reply["text"])
    if not found:
        return "no verdict", False
    if why := unsafe(reply["text"], repo):
        return f"not posted, since {why}", False
    policy = not answer and policy_asked(rows)
    rewrite = found["verdict"] == "rewrite"
    check = check_rewrite(repo, io, story, found, never_lifted(io.slug, n, policy, comments), second) if rewrite else {}
    issues = read_open(io)  # the reviews took minutes, so the body, the claim, the labels and the card are read again before writing
    if issues is None or n not in issues:
        return "not posted, since the story could not be read again or is closed", False
    if rewrite and (issues[n].get("body") or "") != (story.get("body") or ""):
        return "not posted, since the story's body changed during the review", False
    if why := left_alone(io, issues[n], set(issues)):
        return f"not posted, since {why}", False
    lifted = never_lifted(io.slug, n, policy, comments)
    if rewrite and not check["held"]:
        check = barred(issues[n], lifted) or check
    applied = rewrite and not check["held"]
    ask = policy or found["verdict"] == "owner" or bool(check.get("category"))
    kept = {"body": found["body"], "mark": text_mark(issues[n])} if rewrite and ask and not policy else {}  # the owner's yes applies this body as shown (#3698)
    changed = found.get("changed", "")
    retry = found["verdict"] == "retry" and not NO_CHANGE.match(changed) and not lifted
    ref = re.search(r"#(\d+)", found.get("waits on", "")) if found["verdict"] == "leave" and not lifted else None  # the open story a leave waits on (#2568)
    blocker = int(ref[1]) if ref and int(ref[1]) in issues and int(ref[1]) != n else 0
    edit = intake.blocker_edit(issues[n].get("body") or "", io.slug, add=blocker)
    blocker = blocker if edit[0] else 0  # shortcut: a story with no Blocked by line to add the number to is only commented on
    lines = [f"{drain_io.JUDGED}, after a heads down run stopped this story. Verdict: {found['verdict']}.", "",
             f"> Recommended: {found['recommended']}", f"> Reason: {found['reason']}"]
    if answer and not unsafe(answer, repo):
        lines.append(f"> The owner answered: {answer}")
    if found["verdict"] == "owner":
        lines += [f"> Category: {found['category']}", f"> Question: {found['question']}"]
    if check.get("reason"):
        lines.append(f"> Second reviewer: {check['reason']}")
    waits = "The question waits for the owner in `olivercode owner list`, and the card stays where it is."
    if applied:
        lines += ["", "The second reviewer agrees, so the new body replaces the old one, which GitHub's edit history keeps, and the story goes back to Ready."]
    elif retry:
        lines += [f"> Changed since the stop: {changed}", "", "It goes back to Ready once in this run, because of that change."]
    elif rewrite:
        lines += ["", f"The body is unchanged, since {check['held']}. {waits if ask else 'The card stays where it is.'}"]
    elif blocker:
        lines += ["", f"Its Blocked by line now names #{blocker}, so the card goes to Ready and the drain builds the story once #{blocker} closes."]
    elif ask:
        lines += ["", waits]
    elif found["verdict"] == "retry":
        lines += ["", f"The card stays where it is, since {lifted or 'the reply names no change since the stop'}."]
    if kept:
        lines += ["", "The proposed new body, which replaces the story's when you answer yes:", ""] + [f"> {text}" for text in found["body"].splitlines()]
    line = None
    if ask:
        category = "permission" if policy else check.get("category") or found["category"]
        if rewrite and not policy:
            question = f"The rewrite was not applied, since {check['held']}. Will you apply the new body shown on the story?"
        else:
            question = found.get("question") or "Will you allow what the policy asked about, or change the story?"
        held = [i for i, issue in sorted(issues.items()) if n in io.blockers(issue, set(issues))]
        also = f" It holds {', '.join(f'#{i}' for i in held)}." if held else ""
        line = {"kind": "settle", "n": n, "step": f"Story #{n} waits on your answer ({category}): {question}{also}",
                "decision": category if category in owner_queue.OWNER_DECISIONS else "permission",
                "recommend": found["recommended"], "waits": ", ".join(f"#{i}" for i in [n, *held]), **kept}
    card = "Ready" if retry or applied or blocker else ""
    body = f"{found['body']}\n" if applied else edit[0] if blocker else ""
    to = "open" if card else "owner-waits" if ask else "settled"
    refused = move(Story(io, n, "owner-waits" if answer else "stopped"), to, "the settle pass", note="\n".join(lines), line=line, body=body, card=card)
    if refused == "comment":
        return "not posted, since GitHub refused the comment", False
    if refused:  # the body or the Blocked by line was refused, so the card stays where it is
        if applied:
            io.comment(n, f"{drain_io.JUDGED}: GitHub refused the new body, so the body is unchanged and the card stays where it is.")
            return "not rewritten, since GitHub refused the new body", True
        io.comment(n, f"{drain_io.JUDGED}: GitHub refused the Blocked by line, so the body is unchanged and the card stays where it is.")
        return "not blocked, since GitHub refused the body", True
    if card == "Ready":  # a Ready story is built again, so its stop line closes and holds it no more (#3671)
        close_lines(io.slug, n, ("policy-stop",), "the new body replaced the story's" if applied else "the settle pass set the story back on Ready", "")
    if applied:
        repo.setdefault("rewrites", []).append({"story": n, "what": found["recommended"]})
    if blocker:
        record_change(repo, n, "Blocked by", edit[1], edit[2])
    if card and (old := issues[n]["status"]) != card:
        record_change(repo, n, "Status", old, card)
    return "rewrite" if applied else "retry" if retry else "waits" if blocker else "owner" if ask else "leave", True

def owner_yes(answer: str) -> bool:
    """True when the owner's answer is the word yes, the one answer that applies a kept body as shown (#3698)."""
    return re.fullmatch(r"yes\.?", answer.strip(), re.I) is not None

def kept_answer(repo: dict, io, issue: dict, question: dict, still_open: set[int]) -> tuple[str, bool]:
    """Apply the body the owner's yes answered, as its question showed it, and no reviewer reads it again. It is applied only when the story's title and body are
    what they were at the question, the body loosens no gate and `left_alone` passes; otherwise the body stays and the story's comment says why and what the owner
    does next. The question is answered either way and is never queued again (#3698)."""
    n, answered = issue["number"], f"Answered with owner step #{question['id']}."
    repo.setdefault("answers", []).append(question["id"])
    why = ("the story's title or body changed since the question" if text_mark(issue) != question["mark"]
           else loosened(issue, question["body"], io.repo) or left_alone(io, issue, still_open))
    if why:
        move(Story(io, n, "owner-waits"), "settled", "the settle pass", reason=answered,
             note=f"{drain_io.JUDGED}: the owner answered yes, but the body is unchanged, since {why}. Edit the story as you want it and set its card to Ready, "
                  "and the drain builds it as it is.")
        return f"not rewritten, since {why}", True
    refused = move(Story(io, n, "owner-waits"), "open", "the settle pass", reason=answered, card="Ready", body=f"{question['body']}\n",
                   note=f"{drain_io.JUDGED}: the owner answered yes, so the new body replaces the old one, which GitHub's edit history keeps, and the story goes back to Ready.")
    if refused:  # the note goes first, so a refused body is said after it
        if refused == "body":
            io.comment(n, f"{drain_io.JUDGED}: GitHub refused the new body, so the body is unchanged and the card stays where it is.")
        return f"not rewritten, since GitHub refused the {refused}", refused == "body"
    record_change(repo, n, "Status", issue["status"], "Ready")
    repo.setdefault("rewrites", []).append({"story": n, "what": question["recommend"]})
    return "rewrite", True

def split_plan(issue: dict, rows: list[dict]) -> tuple[int, int, list[str]] | None:
    """(finished, total, bodies) when a stop reports `n of m items` with 0 < n < m, m is the story's scenario count, and the story has its scenario fence: each body is the story with the scenarios its builder did not finish, in batches of SPLIT_BATCH (#2042); None otherwise.
    shortcut: the first n scenarios are the finished ones, since a builder works down the story; a report that does not match the count is left as before."""
    body = (issue.get("body") or "").replace("\r\n", "\n")
    report = PROGRESS.search(" ".join(row.get("reason") or "" for row in rows))
    fence = GHERKIN.search(body)
    if not report or not fence:
        return None
    head, *blocks = re.split(r"^(?=[ \t]*Scenario(?: Outline)?:)", fence[1], flags=re.M)
    done, total = int(report[1]), int(report[2])
    if total != len(blocks) or not 0 < done < total:
        return None
    left = blocks[done:]
    bodies = [body[:fence.start(1)] + head + "".join(left[i:i + SPLIT_BATCH]) + body[fence.end(1):] for i in range(0, len(left), SPLIT_BATCH)]
    return done, total, bodies

def split_stopped(io, repo: dict, issue: dict, rows: list[dict], plan: tuple[int, int, list[str]]) -> tuple[str, bool]:
    """File each batch of the remaining scenarios as a story, `part k of K` of the title, then comment on the story what was finished and which stories hold the rest (#2042); the story stays open in Backlog, since no drain lands its finished work (#3186).
    Nothing is filed when a part fails the format check, the report cannot be posted or GitHub refuses part 1: the story's comment gives the reason instead (#3484); returns what the run says of it and whether parts were filed."""
    n, title = issue["number"], issue.get("title") or ""
    done, total, bodies = plan
    report = "\n".join(f"> {row.get('reason') or 'no reason recorded'}" for row in rows)[:FIELD_CHARS * 3]
    if why := unsafe(report, repo):
        return refused_split(io, n, why), False
    parts = [(f"{title} (part {k} of {len(bodies)})"[:120], body) for k, body in enumerate(bodies, 1)]
    flagged = [f"{part}: {problem_reason(problems)}" for part, body in parts
               if (problems := check_body(body, line_numbers=True, root=io.repo, files=True, fit=True) + suite_problems(body))]
    if flagged:
        return refused_split(io, n, "a part fails the format check, " + "; ".join(flagged)), False
    filed = []
    for part, body in parts:
        if (number := board_api.file_story(io.slug, io.repo, part, body, gh=lambda args: io.write(["api", *args]))) is None:
            break
        filed.append(number)
    if not filed:  # shortcut: the owner is asked, and a later run splits again, since this run's settle pass never retries the story
        return refused_split(io, n, "GitHub refused part 1"), False
    io.send_cards()
    nums = ", ".join(f"#{x}" for x in filed)
    stalled = f"GitHub refused part {len(filed) + 1}, so only {len(filed)} of {len(parts)} parts are filed. " if len(filed) < len(parts) else ""
    move(Story(io, n, "stopped"), "open", "the settle pass", card="Backlog")  # a drain builds a Ready story again from the start, which the split replaces
    if (old := issue["status"]) != "Backlog":
        record_change(repo, n, "Status", old, "Backlog")
    record_change(repo, n, "Split into", "nothing", nums)
    io.comment(n, f"{SPLIT}: the builder finished {done} of {total} items, and its work is kept on story/{n}, which no drain lands by itself.\n\n"
                  f"The builder's report:\n{report}\n\n{stalled}The {total - done} items left are filed as {nums}, at most {SPLIT_BATCH} items each. "
                  "This story stays in Backlog.")  # shortcut: a part filed before a refused one is not undone, so a later stop may file it twice
    return f"#{n} is split into {nums}", True

def refused_split(io, n: int, why: str) -> str:
    """Comment on the story why a stop was not split, which names no part of the report, and return what the run says of it (#3186, #3484)."""
    move(Story(io, n, "stopped"), "open", "the settle pass", note=f"Not split: the stop had work to split, and it was not, since {why}. "
         "The story stays in Backlog, and a later stop with work to split is tried again.")
    return f"#{n} is not split, since {why}"

def judge_story(record: dict, repo: dict, io, issue: dict, rows: list, comments: list,
                question: dict | None, allowed, review) -> tuple[str, bool, bool]:
    """Review one stopped story and act on it: (outcome, comment posted, usage limit met)."""
    n = issue["number"]
    session, limited = f"story-{n}", False
    task = f"Story #{n}: {issue.get('title', '')}\n\n{issue.get('body') or ''}\n\n{claims.comment_section(comments)}"  # the run's repos are kept out of it (#3698)
    said = [f"- {r.get('at')}: {r.get('reason') or 'no reason recorded'}" for r in rows]
    if question:
        said += [f"- The owner was then asked: {question['step']}",
                 f"- The owner answered: {question['answer']}"]
    tail = "\n".join([*said, f"Repos in scope, which the story does not name: {', '.join(r['slug'] for r in record['repos'])}"])
    # shortcut: review() logs the reply as the story's own review row, so a failed one drops the
    # model step-up its last build earned; give it a row of its own once one is missed
    def review_with(brief: str, said: str) -> dict:
        nonlocal limited
        reply = review(task, io.repo, session, said, say=lambda *_: None, brief=brief, attempts=1)
        reply["text"] = repo_name_guard.scrub(reply["text"], repo_name_guard.others(repo["slug"]))
        limited = bool(reply.get("usage_limit"))
        return reply

    def second(proposal: str) -> dict | None:
        if agent_loop.logged_spend(session, io.slug) >= agent_loop.BACKSTOP or not allowed():
            return None
        return review_with(CHECK_BRIEF, f"Why it stopped, oldest first:\n{tail}\n\n{proposal}")

    reply = review_with(JUDGE_BRIEF, tail)
    if question and reply["verdict"] != "none" and parse(reply["text"]):
        repo.setdefault("answers", []).append(question["id"])  # no verdict keeps it for later
        move(Story(io, n, "owner-waits"), "settled", "the settle pass", reason=f"Answered with owner step #{question['id']}.")  # closes the ask the owner has answered
    outcome, posted = act(repo, io, issue, rows, comments, reply, second,
                          question["answer"] if question else "")
    return outcome, posted, limited

def settle(record: dict, repo: dict, io, may_review, review=agent_loop.review, say=print, only: dict | None = None) -> list[int]:
    """Judge each story the run's drains stopped in one repo and has not recorded, and each one with a new answer from the owner, and return the numbers put back on Ready; `may_review` is asked before each reviewer and `only` is one answered question, whose story alone is judged.
    `repo` is the run record's entry (`seen`, `judgements`, `answers`), and where OliverCode may write nothing no reviewer starts and nothing is written: the reason is said, or kept as `refused` for the caller that passed `only` (#1744)."""
    seen, judgements = repo.setdefault("seen", {}), repo.setdefault("judgements", {})
    answered = {int(QUESTION_KEY.fullmatch(only["key"])[2]): only} if only else answers(repo, record["start"])
    found = stopped_stories(repo, record["start"])
    new = {} if only else {n: rows for n, rows in found.items() if seen.get(str(n)) != rows[-1].get("at")}
    stops = {**new, **{n: found.get(n, []) for n in answered}}
    if not stops or gh_budget.refusal():
        return []
    if why := io.write_refusal():
        if only:
            repo["refused"] = why  # judge_answer says it in its own line
        else:
            say(f"No stopped story of {io.slug} is judged: {why}.")
        return []
    io.send_cards()  # the drain only queued where it put each card
    issues = read_open(io)
    if issues is None:
        return []
    returned, limited = [], False
    faults = {n: (fault, ns) for fault, ns in shared_faults({n: r for n, r in stops.items() if n in issues and n not in answered}).items() for n in ns}
    for n, rows in sorted(stops.items()):
        key, session, question = str(n), f"story-{n}", answered.get(n)
        at = rows[-1].get("at") if rows else None
        if gh_budget.refusal():
            break
        if n not in issues:  # closed since it stopped
            seen[key] = at
            continue
        if n in faults:  # stories that stopped on one fault get one owner line and no reader (#2930)
            fault, ns = faults[n]
            move(Story(io, n, "stopped"), "owner-waits", "the settle pass", line={"kind": "settle-fault", "n": ns[0], "step": f"Stories {', '.join(f'#{x}' for x in ns)} stopped on one fault, {fault}. It is in the environment and not in the stories, so a reader cannot fix it."})
            judgements[key], seen[key] = {"outcome": "fault", "posted": True}, at
            say(f"#{n} in {io.slug} stopped on {fault}, as {len(ns) - 1} other(s) did, so no reader judges it.")
            continue
        comments, unread = io.own_comments(n)
        if unread:
            continue
        if not question and (judgements.get(key, {}).get("posted") or any((c.get("body") or "").startswith(drain_io.JUDGED) for c in comments)):
            move(Story(io, n, "stopped"), "open", "the settle pass", card="Backlog", note="Parked in Backlog: a second reviewer has judged this story and it has stopped again. "
                 "A drain builds it only once its card is set to Ready.")  # no owner line: the owner decides only what a reader cannot (#3484)
            seen[key] = at
            continue
        if not question and key in judgements:
            seen[key] = at
            continue
        if not question and (plan := split_plan(issues[n], rows)) and not left_alone(io, issues[n], set(issues)):  # the finished items stay, the rest is split (#2042)
            if not barred(issues[n], never_lifted(io.slug, n, policy_asked(rows), [])):  # saved work is what a split expects, so no comments are passed
                said, filed = split_stopped(io, repo, issues[n], rows, plan)
                say(f"Split #{n} in {io.slug}: {said}.")
                if filed:  # a split that files nothing is not a judgement, so a reader never reads its stop as one (#3186)
                    judgements[key] = {"outcome": "split", "posted": True}
                seen[key] = at
                continue
        if question and question.get("body") and owner_yes(question["answer"]):  # the body the owner approved is applied as shown, with no reviewer (#3698)
            outcome, posted = kept_answer(repo, io, issues[n], question, set(issues))
        else:
            allowed = functools.partial(may_review, True) if question else may_review
            if limited or left_alone(io, issues[n], set(issues)) or not allowed():
                continue
            agent_loop.STORY_SLUG[session] = io.slug  # so the reviewer's cost counts toward this repo's story and the run's cap
            if agent_loop.logged_spend(session, io.slug) >= agent_loop.BACKSTOP:
                continue
            judgements[key], seen[key] = {"outcome": "no verdict", "posted": False}, at
            outcome, posted, limited = judge_story(
                record, repo, io, issues[n], rows, comments, question, allowed, review)
        seen[key] = at
        judgements[key] = {"outcome": outcome, "posted": posted}
        say(f"Judged #{n} in {io.slug}: {outcome}.")
        if outcome in ("retry", "rewrite", "waits"):
            returned.append(n)
    if any(q["id"] in repo.get("answers", []) for q in answered.values()):
        returned += [n for n in sorted(issues) if n not in returned and buildable(io, issues[n], set(issues))]
        if not returned:
            say(f"{io.slug} stays done: no story is Ready and can build after the answer.")
    if returned:
        io.send_cards()  # the next drain reads the board, so the cards are sent before it starts
    return returned

def buildable(io, issue: dict, still_open: set[int]) -> bool:
    """True when a drain may start the story now: it passes the drain's own checks, no open story blocks it and no one holds it (#1788)."""
    return not drain_io.skip_reason(issue, io.repo)[1] and not io.blockers(issue, still_open) and not io.claimed(issue)

def judge_answer(item: dict, say=print) -> None:
    """Give the story of an answered question one more judgement (#1659). The run in progress does it between its drains, and when no run will, this call
    does, which takes minutes. A line about no story is only recorded."""
    key = QUESTION_KEY.fullmatch(str(item.get("key")))
    if not key:
        return
    slug, n = key[1], int(key[2])
    with failure_log.locked(spend_record.record_path()):  # the run closes itself to answers under this lock (`close_answers`)
        run = spend_record.active(time.time())
    if any(r["slug"] == slug for r in run.get("repos", [])):
        if run["cap_reached"]:
            say(f"#{n} was not judged: the heads down run's spending cap is reached. The answer stays on owner step #{item['id']}.")
            return
        if not run.get("answers_closed"):
            say(f"The heads down run judges #{n} once more between its drains.")
            return
    path = next((r["path"] for r in spend_record.read().get("repos", []) if r["slug"] == slug), None) or drain_io.resolve_repo(slug.rsplit("/", 1)[-1])
    repo = {"name": Path(path).name, "path": str(path), "slug": slug} if path else {}
    why = "its repo was not found" if not repo else "it is closed, held, claimed, unreadable or out of spend, or GitHub is held"
    if repo:
        try:
            settle({"start": 0, "repos": [repo]}, repo, drain_io.Io(Path(path), slug, "headsdown"), lambda *_: True, say=say, only=item)
        except Exception as exc:  # noqa: BLE001 -- the answer is already recorded, so the fault is only said
            why = f"{type(exc).__name__}: {exc}"
    if str(n) not in repo.get("judgements", {}):
        say(f"#{n} was not judged: {repo.get('refused') or why}. The answer stays on owner step #{item['id']}.")

def landed_subjects(repo: dict, since: float) -> list[str] | None:
    """The subjects of the commits origin's default branch gained since `since', newest first, or None when git cannot say."""
    ran = gitfiles.run(Path(repo["path"]), "log", f"origin/{agent_loop.default_branch(repo['path'])}", f"--since={int(since)}", "-n", "200",
                       "--format=%s", timeout=60)
    return ran.stdout.splitlines() if ran.returncode == 0 else None

def goal_check(record: dict, opened, review=agent_loop.review, say=print) -> dict:
    """Judge the run's stated goal as it ends (#1658): one fresh reviewer, never below Sonnet, reads the goal, the commits that landed during the run and the open stories the repo's own people wrote, in a throwaway checkout, and says met, not met or unknown with its evidence.
    Returns {'verdict', 'evidence'}, the verdict '' when no goal was stated; no reviewer starts without a goal or once the spending cap, a usage limit or a GitHub hold stands, and a not met verdict is queued for the owner."""
    goal = " ".join((record.get("goal") or "").split())
    if not goal:
        return {"verdict": "", "evidence": "No goal was stated."}

    def unknown(why: str) -> dict:
        return {"verdict": "unknown", "evidence": why}

    if record.get("cap_reached"):
        return unknown("The spending cap was reached, so no reviewer started.")
    if record.get("limit") or gh_budget.refusal():
        return unknown("A usage limit or a GitHub hold was on, so no reviewer started.")
    repos = record["repos"]
    subjects, stories = [], []
    for repo in repos:
        landed = landed_subjects(repo, record["start"])
        if landed is None:
            return unknown(f"The commits of {repo['slug']} could not be read.")
        subjects += [f"- {repo['slug']}: {subject}" for subject in landed]
        issues, why = opened(repo)
        if issues is None:
            return unknown(f"The open stories of {repo['slug']} could not be read: {why}")
        stories += [f"- {repo['slug']} #{i['number']}: {i.get('title', '')}\n{i.get('body') or ''}" for i in issues if claims.own_people(i)]
    first, checkout = Path(repos[0]["path"]), Path(tempfile.mkdtemp(prefix="headsdown-goal-"))
    # shortcut: the checkout is the first repo's, so a goal across several repos reads the others through their commits and stories only, upgrade when a goal needs their code
    with gitfiles.temp_worktree(first, f"origin/{agent_loop.default_branch(first)}", checkout, timeout=120) as made:
        if not made:
            return unknown("The reviewer's checkout could not be made.")
        reply = review(f"The goal: {goal}\n\nRepos in scope: {', '.join(r['slug'] for r in repos)}\n\n" + ("\n\n".join(stories) or "No open story was written by the repos' own people."),
                       checkout, "headsdown-goal", "\n".join(subjects) or "No commit landed during the run.", say=lambda *_: None, brief=GOAL_BRIEF,
                       attempts=1, model_name=agent_loop.READER)  # Sonnet at least: the goal is judged by a reader no weaker than the one that reads a commit
    line = "" if reply["verdict"] == "none" else agent_loop.verdict_line(reply["text"], r"verdict (?:met|not met|unknown)")[0]
    found = re.match(r"verdict (not met|met|unknown)\b", line)  # the verdict alone: a reason after it is not part of the verdict
    evidence = " ".join(fields(reply["text"]).get("evidence", "").split()) if found else ""
    if not found or not evidence:
        return unknown("The reviewer gave no verdict with its evidence.")
    verdict = found.group(1)
    if verdict == "not met":
        owner_queue.add("headsdown", f"The heads down run's goal was not met: {goal}. The run report gives the evidence.",
                      key=f"goal:{int(record['start'])}", decision=None)
    say(f"The goal was checked: {verdict}.")
    return {"verdict": verdict, "evidence": evidence}
