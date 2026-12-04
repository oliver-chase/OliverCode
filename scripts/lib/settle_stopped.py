"""A second reviewer judges the stories a heads down run's drains stopped (#1655), and a rewrite it recommends is checked and applied (#1657).

Between drains the run calls `settle`. Each story a drain of the run stopped and left in Backlog or Ready gets one fresh reader (`agent_loop.review`)
with its own brief, once in the run, and its recommended option and reason are commented on the story, which marks it judged. No reviewer reads a story
that is owner-gated, held by an open blocker, claimed or written by an outside account, and none starts once the story or the run has no spend left. A
reply with no verdict, or one that holds a secret or another repo's name, writes nothing to GitHub, and the run record says so. A question only the
owner can answer, which every policy ask is, joins the owner queue under `settle:OWNER/NAME#N`, and a judged story that stops again queues one line
under `settle-again:OWNER/NAME#N`. A story's card goes to Ready for a `retry` verdict that names what changed since the stop, or with an applied rewrite.
A `rewrite` verdict carries the new body, which replaces the old one only when it passes `loosened`, a second fresh reviewer agrees and the body did not
change meanwhile. A `security` story's rewrite goes to the owner, as does one the second reviewer does not agree to. Neither change is made to a story
whose stop only the owner may lift. A label is never changed.

A question the owner answers (`owner done ID --answer`) gives its story one more judgement, which reads the answer (#1659). The answer lifts the hold of
a policy ask and closes the drain's own line for it. Saved partial work, a weakened-test refusal and a `security` label hold as before. The run in progress
judges it between drains, also while ending but never past its cap, and with no run to do it `owner done` judges it itself. A groom question's answer
is judged the same way, and an answer that leaves a Ready story a drain can build restarts its repo; with none the repo stays done and says why (#1788).

When a heads down run ends, `goal_check` has one fresh reviewer judge the run's stated goal against the commits that landed during the run and the
open stories the repo's own people wrote (#1658). A not met verdict is queued for the owner; nothing starts or reopens.

`groom` (#1667) runs once before a run's first drain and once more when a repo's open stories have grown by a quarter. One fresh reviewer reads the
repo's own open stories and the board sweep's findings and proposes operations: a move between P1 and P2, a blocker added or a completed one removed,
or an exact duplicate closed as not planned. `groom` writes only those, after reading each story and its claim again, and queues every other question.

A stop whose report says `n of m items` done, with some left, is split instead of judged (#2042): the story's finished part is commented on it, and each
batch of at most 20 remaining scenarios is filed as a story of its own. No reviewer starts for it.
"""

from __future__ import annotations

import functools
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from lib import agent_loop, cmd_dispatch, cmd_drain, cmd_owner, cmd_status, failure_log, gh_budget, gitfiles, intake, local_config, repo_name_guard
from lib.fleet_name_check import fleet_names
from lib.open_issues import owner_gated, priority

from check_story_format import check_body  # noqa: E402  the lib imports above put the backlog skill's scripts on the path

QUESTION_KEY = re.compile(r"(?:settle(?:-again)?|groom):(.+)#(\d+)")  # the owner-queue key of a question about one story, a groom's too (#1788)
FIELD_CHARS = 600  # the most of one line of a reply that is posted or queued
FIELD = re.compile(r"^[ \t>*_-]*(RECOMMENDED|REASON|CHANGED|CATEGORY|QUESTION|EVIDENCE)[ \t*_]*:[ \t*_]*(.*?)[ \t*_]*$", re.I | re.M)
NO_CHANGE = re.compile(r"(?:none|nothing|no changes?|n/?a)\b|-*$", re.I)
NEW_BODY = re.compile(r"^[ \t>*_#-]*NEW BODY[ \t*_]*:[ \t*_]*$", re.I | re.M)
KEPT_LINES = ("Epic", "Blocked by", "Removes tests", "Removes assertions", "Renames", "Creates")  # a rewrite keeps these lines, as it keeps the fields and the check below
FIELD_VALUE = re.compile(r"\b(Priority|Size|Work type):[ \t*]*(\w+)", re.I)
SCENARIO = re.compile(r"^\s*Scenario(?: Outline)?:\s*(.*?)\s*$", re.M)
OWNER_CATEGORIES = "release, permission, spending, deleting, public change, account change or outside write"
JUDGE_BRIEF = ("You are a second reviewer of one backlog story that a heads down run stopped without landing it. You get the story, the comments of the repo's own "
               "people and why it stopped, and you may read and search the repo to settle a point they leave open. Change nothing. Recommend one next step. The verdict "
               "is `retry` only when something changed since the stop that lets a new build pass, and you name that change. It is `owner` when the next step needs a "
               "release, a permission, spending, deleting, a public change, an account change or a write outside the repos in scope. It is `rewrite` when a fault in "
               "the story itself stops a build and a new body fixes it while asking no less. A new body keeps the Epic, Blocked by, Priority, Size, Work type, "
               "Removes tests, Removes assertions, Renames and Creates lines and the Check before landing section as they are, every scenario name and Files area path, names five code files "
               "at most and keeps the story's format. It is `leave` in every other case. Reply with these lines, each on one line:\n"
               "VERDICT: retry, rewrite, owner or leave\n"
               "RECOMMENDED: the one option you recommend\n"
               "REASON: why you recommend it\n"
               "CHANGED: for retry only, what changed since the stop\n"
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
SWEEP = Path(local_config.OC_ROOT) / "skills" / "backlog" / "scripts" / "check_board_hygiene.py"
GROOM_OPS = re.compile(r"^[ \t>*_-]*(MOVE|BLOCK|UNBLOCK|DUPLICATE|ASK)[ \t*_]*:[ \t*_]*(.*?)[ \t*_]*$", re.I | re.M)
GROOM_ARGS = {"MOVE": re.compile(r"#(\d+) to (P\d)\b"), "BLOCK": re.compile(r"#(\d+) by #(\d+)\b"), "UNBLOCK": re.compile(r"#(\d+) from #(\d+)\b"),
              "DUPLICATE": re.compile(r"#(\d+) of #(\d+)\b"), "ASK": re.compile(r"#(\d+)\b")}
STEP = re.compile(r"^\s*(?:Given|When|Then|And|But|Examples|\|)")  # the lines a scenario holds under its title
SPLIT = "Split into smaller stories by the heads down run"  # how the comment on a story its builder split starts (#2042)
SPLIT_BATCH = 20  # the most scenarios one split story names (#2042)
PROGRESS = re.compile(r"\b(\d+) of (\d+) items\b")  # a builder's report of the items it finished out of all (#2042)
GHERKIN = re.compile(r"^```gherkin\n(.*?)^```", re.M | re.S)  # the fence a story's scenarios sit in (#2042)


def stopped_stories(repo: dict, since: float) -> dict[int, list[dict]]:
    """The stopped rows a drain wrote for each story of the repo since the run started, oldest first, by story number.
    shortcut: a `dispatch` of a story during the run writes the same rows and counts too; tell them apart once a row names its run."""
    found: dict[int, list[dict]] = {}
    for row in intake.run_rows():
        story = re.fullmatch(r"story-(\d+)", str(row.get("story")))
        if (story and row.get("stage") == "stopped" and intake.runner(row) == "drain" and cmd_status._epoch(row.get("at")) >= int(since)
                and (row["slug"] == repo["slug"] if row.get("slug") else row.get("repo") == repo["name"])):
            found.setdefault(int(story[1]), []).append(row)
    return found


def answers(repo: dict, since: float) -> dict[int, dict]:
    """The questions about the repo's stories that the owner answered since `since` and `repo` has not judged on, by story number (#1659)."""
    found = {}
    for item in cmd_owner.items():
        key = QUESTION_KEY.fullmatch(str(item.get("key")))
        if key and key[1] == repo["slug"] and item.get("answer") and item["id"] not in repo.get("answers", []) and cmd_status._epoch(item.get("closed")) >= int(since):
            found[int(key[2])] = item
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
                                                 for section in cmd_dispatch.CHECK_SECTION.findall(body)]
    return parts


def loosened(issue: dict, new: str, root) -> str:
    """Why the new body may not replace the story's, judged by code against the old one, or ''."""
    old = (issue.get("body") or "").replace("\r\n", "\n")
    was, now = frozen(old), frozen(new)
    if changed := [name for name in was if was[name] != now[name]]:
        return f"the rewrite changes {', '.join(changed)}"
    if gone := Counter(SCENARIO.findall(old)) - Counter(SCENARIO.findall(new)):
        return f"the rewrite drops the scenario {', '.join(gone)}"
    if gone := set(intake.files_area(old)) - set(intake.files_area(new)):
        return f"the rewrite drops {', '.join(sorted(gone))} from the Files area"
    problems = check_body(new, blocker=True, line_numbers=True, root=root, files=True, fit=True, title=issue.get("title") or "")
    return f"the rewrite fails the format check: {'; '.join(part for part, _ in problems)}" if problems else ""


def unsafe(text: str, repo: dict) -> str:
    """Why a reply may not be posted or queued, or '': the commit gate's secret patterns, the owner queue's secret check and the repo name check, which
    leaves out the story's own repo."""
    if cmd_owner.holds_secret(text) or any(shape.search(text) for shape in cmd_status.secret_shapes()):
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
    """Comment the judgement on the story, as the reviewer read it, then queue the owner's question, replace the body or return the card to Ready as it
    calls for. `answer` is the owner's, which lifts a policy ask's hold and is quoted for the next builder. Returns (the outcome the run record keeps, True
    when the comment was posted or queued)."""
    n = story["number"]
    found = None if reply["verdict"] == "none" else parse(reply["text"])
    if not found:
        return "no verdict", False
    if why := unsafe(reply["text"], repo):
        return f"not posted, since {why}", False
    policy = not answer and any(str(row.get("reason", "")).startswith(cmd_drain.POLICY) for row in rows)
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
    changed = found.get("changed", "")
    retry = found["verdict"] == "retry" and not NO_CHANGE.match(changed) and not lifted
    lines = [f"{cmd_drain.JUDGED}, after a heads down run stopped this story. Verdict: {found['verdict']}.", "",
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
    elif ask:
        lines += ["", waits]
    elif found["verdict"] == "retry":
        lines += ["", f"The card stays where it is, since {lifted or 'the reply names no change since the stop'}."]
    if io.comment(n, "\n".join(lines)) is False:
        return "not posted, since GitHub refused the comment", False
    if ask:
        category = "permission" if policy else check.get("category") or found["category"]
        if rewrite and not policy:
            question = f"The rewrite was not applied, since {check['held']}. Will you change the story as recommended?"
        else:
            question = found.get("question") or "Will you allow what the policy asked about, or change the story?"
        held = [i for i, issue in sorted(issues.items()) if n in io.blockers(issue, set(issues))]
        also = f" It holds {', '.join(f'#{i}' for i in held)}." if held else ""
        queue(io, "settle", n, f"Story #{n} waits on your answer ({category}): {question}{also}", category=category,
              recommend=found["recommended"], waits=", ".join(f"#{i}" for i in [n, *held]))
    if applied:
        if io.write(["api", "-X", "PATCH", f"repos/{io.slug}/issues/{n}", "-f", f"body={found['body']}\n"]).returncode:
            io.comment(n, f"{cmd_drain.JUDGED}: GitHub refused the new body, so the body is unchanged and the card stays where it is.")
            return "not rewritten, since GitHub refused the new body", True
        repo.setdefault("rewrites", []).append({"story": n, "what": found["recommended"]})
    if retry or applied:
        io.set_card(n, {"status": "Ready"})
        if (old := issues[n]["status"]) != "Ready":
            repo.setdefault("changes", []).append({"story": n, "field": "Status", "old": old, "new": "Ready"})
    return "rewrite" if applied else "retry" if retry else "owner" if ask else "leave", True


def split_plan(issue: dict, rows: list[dict]) -> tuple[int, int, list[str]] | None:
    """(finished, total, bodies) when a stop reports `n of m items` with 0 < n < m, m is the story's scenario count, and the story has its scenario fence:
    each body is the story with the scenarios its builder did not finish, in batches of SPLIT_BATCH. None otherwise (#2042).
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


def split_stopped(io, repo: dict, issue: dict, rows: list[dict], plan: tuple[int, int, list[str]]) -> str:
    """File each batch of the remaining scenarios as a story, `part k of K` of the title, then comment on the story what was finished and which stories hold
    the rest (#2042). The story stays open in Backlog, so a story that waits on it keeps waiting. Nothing is filed when a part fails the format check or the
    report cannot be posted. Returns what the run says of it."""
    n, title = issue["number"], issue.get("title") or ""
    done, total, bodies = plan
    report = "\n".join(f"> {row.get('reason') or 'no reason recorded'}" for row in rows)[:FIELD_CHARS * 3]
    if why := unsafe(report, repo):
        return f"#{n} is not split, since {why}"
    parts = [(f"{title} (part {k} of {len(bodies)})"[:120], body) for k, body in enumerate(bodies, 1)]
    if any(check_body(body, blocker=True, line_numbers=True, root=io.repo, files=True, fit=True, title=part) for part, body in parts):
        return f"#{n} is not split, since a part fails the format check"
    filed = []
    for part, body in parts:
        if (number := intake.file_story(io.slug, io.repo, part, body, gh=lambda args: io.write(["api", *args]))) is None:
            break
        filed.append(number)
    io.send_cards()
    nums = ", ".join(f"#{x}" for x in filed) or "none"
    stalled = f"GitHub refused part {len(filed) + 1}, so only {len(filed)} of {len(parts)} parts are filed. " if len(filed) < len(parts) else ""
    io.set_card(n, {"status": "Backlog"})  # a drain builds a Ready story again from the start, which the split replaces
    io.comment(n, f"{SPLIT}: the builder finished {done} of {total} items, and its work is kept on story/{n}, which no drain lands by itself.\n\n"
                  f"The builder's report:\n{report}\n\n{stalled}The {total - done} items left are filed as {nums}, at most {SPLIT_BATCH} items each. "
                  "This story stays in Backlog.")  # shortcut: a part filed before a refused one is not undone, so a later stop may file it twice
    return f"#{n} is split into {nums}"


def settle(record: dict, repo: dict, io, may_review, review=agent_loop.review, say=print, only: dict | None = None) -> list[int]:
    """Judge each story the run's drains stopped in one repo and has not recorded, and each one with a new answer from the owner, and return the numbers put
    back on Ready. `may_review` is asked before each reviewer, a rewrite's second one included, and says whether the run has the time and money for one.
    For an answered story it is asked with True, since a run that is ending still judges that one. `only` is one answered
    question, whose story alone is judged. `repo` is the run record's entry: `seen` holds the time of each story's last recorded stop, `judgements` each
    story's newest try in the run, and `answers` the answered questions already judged on. Where OliverCode may write nothing, no reviewer starts and
    nothing is written: the reason is said, or kept as `refused` for the caller that passed `only` (#1744)."""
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
    returned, limited, judged = [], False, False
    for n, rows in sorted(stops.items()):
        key, session, question = str(n), f"story-{n}", answered.get(n)
        at = rows[-1].get("at") if rows else None
        if gh_budget.refusal():
            break
        if n not in issues:  # closed since it stopped
            seen[key] = at
            continue
        comments, unread = io.own_comments(n)
        if unread:
            continue
        if not question and (judgements.get(key, {}).get("posted") or any((c.get("body") or "").startswith(cmd_drain.JUDGED) for c in comments)):
            queue(io, "settle-again", n, f"Story #{n} was judged by a second reviewer and has stopped again, so its next step is yours.")
            seen[key] = at
            continue
        if not question and key in judgements:
            seen[key] = at
            continue
        if not question and (plan := split_plan(issues[n], rows)) and not left_alone(io, issues[n], set(issues)):  # the finished items stay, the rest is split (#2042)
            judgements[key], seen[key] = {"outcome": "split", "posted": True}, at
            say(f"Split #{n} in {io.slug}: {split_stopped(io, repo, issues[n], rows, plan)}.")
            continue
        allowed = functools.partial(may_review, True) if question else may_review
        if limited or left_alone(io, issues[n], set(issues)) or not allowed():
            continue
        agent_loop.STORY_SLUG[session] = io.slug  # so the reviewer's cost counts toward this repo's story and the run's cap
        def spent_out() -> bool:
            return agent_loop.logged_spend(session, io.slug) >= agent_loop.BACKSTOP

        if spent_out():
            continue
        judgements[key], seen[key] = {"outcome": "no verdict", "posted": False}, at
        task = (f"Story #{n}: {issues[n].get('title', '')}\nRepos in scope: {', '.join(r['slug'] for r in record['repos'])}\n\n"
                f"{issues[n].get('body') or ''}\n\n{cmd_dispatch.comment_section(comments)}")
        said = [f"- {row.get('at')}: {row.get('reason') or 'no reason recorded'}" for row in rows]
        if question:
            said += [f"- The owner was then asked: {question['step']}", f"- The owner answered: {question['answer']}"]
        tail = "\n".join(said)
        # shortcut: review() logs the reply as the story's own review row, so a failed one drops the model step-up its last build earned; give it a row of its own once one is missed

        def review_with(brief: str, said: str) -> dict:
            nonlocal limited
            reply = review(task, io.repo, session, said, say=lambda *_: None, brief=brief, attempts=1)  # nothing it says is printed before it is checked
            limited = bool(reply.get("usage_limit"))
            return reply

        def second(proposal: str) -> dict | None:
            if spent_out() or not allowed():
                return None
            return review_with(CHECK_BRIEF, f"Why it stopped, oldest first:\n{tail}\n\n{proposal}")

        reply = review_with(JUDGE_BRIEF, tail)
        if question and reply["verdict"] != "none" and parse(reply["text"]):  # a verdict spends the answer; a review that gives none keeps it for the next run (#1869)
            judged = True
            repo.setdefault("answers", []).append(question["id"])
            for item in cmd_owner.open_items():
                if item.get("key") == f"policy-stop:{io.slug}#{n}":  # the drain's line for the ask the owner has now answered
                    cmd_owner.close(item["id"], f"Answered with owner step #{question['id']}.")
        outcome, posted = act(repo, io, issues[n], rows, comments, reply, second, question["answer"] if question else "")
        judgements[key] = {"outcome": outcome, "posted": posted}
        say(f"Judged #{n} in {io.slug}: {outcome}.")
        if outcome in ("retry", "rewrite"):
            returned.append(n)
    if judged:  # an answer may free work already on the board, which restarts the repo too (#1788)
        returned += [n for n in sorted(issues) if n not in returned and buildable(io, issues[n], set(issues))]
        if not returned:
            say(f"{io.slug} stays done: no story is Ready and can build after the answer.")
    if returned:
        io.send_cards()  # the next drain reads the board, so the cards are sent before it starts
    return returned


def buildable(io, issue: dict, still_open: set[int]) -> bool:
    """True when a drain may start the story now: it passes the drain's own checks, no open story blocks it and no one holds it (#1788)."""
    return not cmd_drain.skip_reason(issue, io.repo)[1] and not io.blockers(issue, still_open) and not io.claimed(issue)


def judge_answer(item: dict, say=print) -> None:
    """Give the story of an answered question one more judgement (#1659). The run in progress does it between its drains, and when no run will, this call
    does, which takes minutes. A line about no story is only recorded."""
    key = QUESTION_KEY.fullmatch(str(item.get("key")))
    if not key:
        return
    from lib import cmd_headsdown  # it imports this module
    slug, n = key[1], int(key[2])
    with failure_log.locked(cmd_headsdown.record_path()):  # the run closes itself to answers under this lock (`close_answers`)
        run = cmd_headsdown.active(time.time())
    if any(r["slug"] == slug for r in run.get("repos", [])):
        if run["cap_reached"]:
            say(f"#{n} was not judged: the heads down run's spending cap is reached. The answer stays on owner step #{item['id']}.")
            return
        if not run.get("answers_closed"):
            say(f"The heads down run judges #{n} once more between its drains.")
            return
    path = next((r["path"] for r in cmd_headsdown.read().get("repos", []) if r["slug"] == slug), None) or cmd_drain.resolve_repo(slug.rsplit("/", 1)[-1])
    repo = {"name": Path(path).name, "path": str(path), "slug": slug} if path else {}
    why = "its repo was not found" if not repo else "it is closed, held, claimed, unreadable or out of spend, or GitHub is held"
    if repo:
        try:
            settle({"start": 0, "repos": [repo]}, repo, cmd_drain.Io(Path(path), slug, "headsdown"), lambda *_: True, say=say, only=item)
        except Exception as exc:  # noqa: BLE001 -- the answer is already recorded, so the fault is only said
            why = f"{type(exc).__name__}: {exc}"
    if str(n) not in repo.get("judgements", {}):
        say(f"#{n} was not judged: {repo.get('refused') or why}. The answer stays on owner step #{item['id']}.")


def sweep_findings(repo: dict) -> list[str] | None:
    """The board sweep's findings for the repo, one line each, [] when it is clean, or None when it did not run. The sweep runs as its own process, since
    its helpers exit on a failed read (#1667)."""
    config = Path(repo["path"]) / "docs" / "backlog-config.json"
    try:
        ran = subprocess.run([sys.executable, str(SWEEP), "--config", str(config)], capture_output=True, text=True, timeout=900)
    except (OSError, subprocess.SubprocessError):
        return None
    if ran.returncode == 0:
        return []
    if ran.returncode == 1 and "finding(s)" in ran.stdout:
        return [line.strip()[2:] for line in ran.stdout.splitlines() if line.startswith("  - ")]
    return None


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


def named_blockers(body: str, slug: str) -> set[int]:
    """The same-repo stories a body's Blocked by line names, read as `cmd_drain.Io.blockers` reads them."""
    return {int(n) for line in cmd_drain.BLOCKED_BY.findall(body) if not line.lower().startswith("none")
            for repo, n in cmd_drain.ISSUE_REF.findall(line) if repo.lower() in ("", slug.lower())}


def blocker_edit(body: str, slug: str, drop: int = 0, add: int = 0) -> tuple[str, str, str]:
    """The body with its Blocked by line's same-repo `#drop` taken out and `#add` put in, as (body, old value, new value). ('', '', '') when no such line
    holds a story number or `none`. shortcut: a line keeps its story numbers only, so prose after a number is dropped; upgrade when a groom must keep it."""
    line = cmd_drain.BLOCKED_BY.search(body)
    if not line:
        return "", "", ""
    old = line.group(1).strip()
    refs = list(cmd_drain.ISSUE_REF.finditer(old))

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
        todo += named_blockers(fresh[number].get("body") or "", slug)
    return False


def scenario_steps(body: str) -> list[str]:
    """Each scenario of a body as one text: its title line and the Given, When, Then and And lines under it, with whitespace joined."""
    lines = body.replace("\r\n", "\n").splitlines()
    steps = []
    for i, line in enumerate(lines):
        if re.match(r"\s*Scenario(?: Outline)?:", line):
            block = [line]
            for step in lines[i + 1:]:
                if not STEP.match(step):  # shortcut: an Examples table is compared as its rows, and a scenario's steps end at the first other line
                    break
                block.append(step)
            steps.append(" ".join(" ".join(block).split()))
    return steps


def same_work(dup: str, kept: str) -> bool:
    """True when every scenario, Files area path and Removes tests, Creates and Renames line of `dup` already stands word for word in `kept` (#1667)."""
    steps = scenario_steps(dup)
    if not steps or not all(step in " ".join(kept.split()) for step in steps):
        return False
    if set(intake.files_area(dup)) - set(intake.files_area(kept)):
        return False
    dup_parts, kept_parts = frozen(dup), frozen(kept)
    return all(set(dup_parts[name]) <= set(kept_parts[name]) for name in ("Removes tests", "Removes assertions", "Renames", "Creates"))


def groomable(io, issue: dict, snapshot: str | None) -> str:
    """Why a groom may not write to the story now, or ''. `snapshot` is its body when the reviewer read it, which the groom checks again before each write."""
    if issue.get("status") not in ("Backlog", "Ready"):
        return "its card is in neither Backlog nor Ready"
    if not cmd_dispatch.own_people(issue):
        return cmd_dispatch.OUTSIDER
    if owner_gated(issue) or cmd_drain.is_epic(issue):
        return "it is owner-gated or an epic"
    if snapshot is None or (issue.get("body") or "") != snapshot:
        return "it changed since it was read"
    return io.claimed(issue)


def write_body(io, n: int, body: str) -> bool:
    return not io.write(["api", "-X", "PATCH", f"repos/{io.slug}/issues/{n}", "-f", f"body={body}"]).returncode


def ask(io, repo: dict, n: int, question: str, recommend: str) -> str:
    """Queue the owner's question about story n with the groom's recommendation, and change nothing else (#1667)."""
    if why := unsafe(f"{question} {recommend}", repo):
        return f"Not asked about #{n}, since {why}."
    queue(io, "groom", n, f"Story #{n} needs your decision: {question}", recommend=recommend, waits=f"#{n}")
    repo.setdefault("asked", []).append({"story": n, "question": question})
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
    if not body or m not in named_blockers(issue.get("body") or "", io.slug):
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
    if n in named_blockers(kept.get("body") or "", io.slug) or not same_work(issue.get("body") or "", kept.get("body") or ""):
        return ask(io, repo, n, question, reason)
    edits = {}
    for x in sorted(x for x in fresh if x != n and n in named_blockers(fresh[x].get("body") or "", io.slug)):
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
    if why := unsafe(text, repo):
        return f"#{n} is closed, but its comment is not posted, since {why}."
    io.comment(n, text)
    io.set_card(n, {"status": "Complete"})
    repo.setdefault("changes", []).extend([{"story": n, "field": "State", "old": "open", "new": "closed as not planned"},
                                           {"story": n, "field": "Status", "old": issue.get("status"), "new": "Complete"}])
    return f"Closed #{n} as a duplicate of #{m}."


def groom(record: dict, repo: dict, io, may_review, review=agent_loop.review, sweep=sweep_findings, say=print) -> bool:
    """Groom the repo's open stories once when the run starts, and once more when their number has grown by a quarter (#1667). One fresh reviewer, never
    below Sonnet, reads the repo's own stories and the board sweep's findings, and proposes operations. Each is read again and its claim checked before it
    is written, and a reply with no verdict, a secret or another repo's name changes nothing. `may_review` is asked before the reviewer starts. Where
    OliverCode may write nothing, one line says why, no reviewer starts and a later call tries again (#1744). Returns True when the reviewer was asked,
    which the growth groom counts as the run's one."""
    state = repo.setdefault("groom", {})
    if gh_budget.refusal() or (issues := read_open(io)) is None:
        return False
    count = sum(1 for issue in issues.values() if not cmd_drain.is_epic(issue))
    first = "count" not in state
    if not first and (state.get("grown") or not (count > state["count"] and count >= state["count"] * GROW)):
        return False
    if why := io.write_refusal():
        say(f"The backlog of {io.slug} is not groomed: {why}.")
        return False
    stories = {n: issue for n, issue in issues.items() if not cmd_drain.is_epic(issue) and cmd_dispatch.own_people(issue)}
    if not stories or not may_review():
        return False
    if first:  # counted only once the reviewer may start, so a first groom without a budget is not spent (#1869)
        state["count"] = count
    else:
        state["grown"] = True
    snapshot = {n: issue.get("body") or "" for n, issue in issues.items()}
    findings = sweep(repo)
    tail = "The board sweep did not run." if findings is None else "\n".join(f"- {line}" for line in findings) or "The board sweep found nothing."
    task = f"Repo: {io.slug}\n\n" + "\n\n".join(f"Story #{n}: {issue.get('title', '')}\nCard: {issue.get('status') or 'none'}\n{issue.get('body') or ''}"
                                               for n, issue in sorted(stories.items()))
    agent_loop.STORY_SLUG[GROOM_SESSION] = io.slug  # so the reviewer's cost counts toward this repo's spending
    reply = review(task, io.repo, GROOM_SESSION, tail, say=lambda *_: None, brief=GROOM_BRIEF, attempts=1, model_name=agent_loop.READER)
    ops = None if reply["verdict"] == "none" else groom_ops(reply["text"])
    if ops is None:
        say(f"The backlog groom of {io.slug} gave no verdict, so nothing changed.")
        return True
    if why := unsafe(reply["text"], repo):
        say(f"The backlog groom of {io.slug} is not applied, since {why}.")
        return True
    changes = len(repo.get("changes", []))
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
    if len(repo.get("changes", [])) > changes:
        io.send_cards()  # the next drain reads the board, so the cards are sent before it starts
    return True


def landed_subjects(repo: dict, since: float) -> list[str] | None:
    """The subjects of the commits origin's default branch gained since `since', newest first, or None when git cannot say."""
    ran = gitfiles.run(Path(repo["path"]), "log", f"origin/{agent_loop.default_branch(repo['path'])}", f"--since={int(since)}", "-n", "200",
                       "--format=%s", timeout=60)
    return ran.stdout.splitlines() if ran.returncode == 0 else None


def goal_check(record: dict, opened, review=agent_loop.review, say=print) -> dict:
    """Judge the run's stated goal as it ends (#1658): one fresh reviewer, never below Sonnet, reads the goal, the commits that landed during the run and
    the open stories the repo's own people wrote, in a throwaway checkout, and says met, not met or unknown with its evidence. `opened` reads a repo's open
    stories as `cmd_status.board_open` does. Returns {'verdict', 'evidence'}, the verdict '' when no goal was stated. No reviewer starts without a goal, or
    once the spending cap, a usage limit or a GitHub hold stands. A not met verdict is queued for the owner, and nothing else changes."""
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
        stories += [f"- {repo['slug']} #{i['number']}: {i.get('title', '')}\n{i.get('body') or ''}" for i in issues if cmd_dispatch.own_people(i)]
    tmp = Path(tempfile.mkdtemp(prefix="headsdown-goal-"))
    first, checkout = Path(repos[0]["path"]), tmp / "checkout"
    try:
        # shortcut: the checkout is the first repo's, so a goal across several repos reads the others through their commits and stories only, upgrade when a goal needs their code
        if gitfiles.run(first, "worktree", "add", "--detach", str(checkout), f"origin/{agent_loop.default_branch(first)}", timeout=120).returncode:
            return unknown("The reviewer's checkout could not be made.")
        reply = review(f"The goal: {goal}\n\nRepos in scope: {', '.join(r['slug'] for r in repos)}\n\n" + ("\n\n".join(stories) or "No open story was written by the repos' own people."),
                       checkout, "headsdown-goal", "\n".join(subjects) or "No commit landed during the run.", say=lambda *_: None, brief=GOAL_BRIEF,
                       attempts=1, model_name=agent_loop.READER)  # Sonnet at least: the goal is judged by a reader no weaker than the one that reads a commit
    finally:
        gitfiles.run(first, "worktree", "remove", "--force", str(checkout), timeout=120)
        shutil.rmtree(tmp, ignore_errors=True)
    word = "" if reply["verdict"] == "none" else agent_loop.verdict_line(reply["text"], r"verdict (?:met|not met|unknown)")[0]
    evidence = " ".join(fields(reply["text"]).get("evidence", "").split()) if word else ""
    if not word or not evidence:
        return unknown("The reviewer gave no verdict with its evidence.")
    verdict = word.split(" ", 1)[1]
    if verdict == "not met":
        cmd_owner.add("headsdown", f"The heads down run's goal was not met: {goal}. The run report gives the evidence.",
                      extra={"key": f"goal:{int(record['start'])}"})
    say(f"The goal was checked: {verdict}.")
    return {"verdict": verdict, "evidence": evidence}
