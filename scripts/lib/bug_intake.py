"""Bug intake: a failure OliverCode's own code caused becomes one story, once a fresh reader has checked it. Standard library only."""

from __future__ import annotations

import datetime
import json
import re
import sys
from pathlib import Path

from lib import agent_loop, cmd_owner, failure_log, gitfiles, open_issues
from lib.slowdowns import (
    close_recovered, middle, queue_slowdown, scheduled_task, sides, slowdown_task, slowdowns, task_slowdowns,
)
from lib.intake import api_json, engine_checkout, epic_of, failed_ci_run, file_story, gh_api, public_text, refused, signature
from lib.local_config import BACKLOG_CONFIG, LOCAL_BACKLOG_CONFIG, OC_ROOT, backlog_config, has_backlog_config, is_maintainer, setting


# Bug intake: a failure OliverCode's own code caused becomes one story, once a fresh reader has checked it. The failure log is no source, since its gate blocks are the
# gates working; the hook-crash rows are the one exception. Every signature is read once and kept in bug-seen.json with the reader's verdict.
# A fault in OliverCode's own code is the maintainer's: an install whose settings name no engineBranch neither reads nor files one.
DAILY_CAP = 3
MAX_READS = 3
SEEN_DAYS = 90  # how long a record with no story, no body and no open rise stays in bug-seen.json
LOG_LINES = 40  # the end of a failing CI job's log, which is where the failure is
CRASH = re.compile(r"^(Drain blocked: (the worker crashed|the landing queue crashed|The model finished, but nothing checked)|Close refused:)")
OWN_CRASH = re.compile(r"^Drain blocked: the (worker|landing queue) crashed")  # the runner's own code raised
LANDING = re.compile(r"^Landing refused: ([a-z][a-z-]+)$")  # a landing the gate refused, by its RESULT kind
CAUSE = re.compile(r"^\W*(?:Proposed fix|Root cause):\**\s*(.+)$", re.M)  # the cause a reader states, in a slowdown or a bug line
STORY_ASK = ("a line `Title: <short title>`, "
             "then `**As the owner**, I want ..., so that ...`, a gherkin block in which every scenario has a Given, a When and a Then line, in that order, "
             "`Root cause: <file::function>`, the smallest change that fixes the cause (removing or reusing code before adding any), "
             "`Existing coverage checked: <what you searched>`, `Size: XS|S|M|L|XL. Work type: Story.` and `Files area: <every file the fix changes, not folders, with their tests and guides listed in the same story>`. No scenario sets a line-count target. Leave out the Epic, Blocked by and Priority lines, "
             "which the runner adds.")
BUG_BRIEF = ("You are a fresh reader of one failure OliverCode found. Read it against this checkout with Read, Grep and Glob, and change nothing. Open the files the failure "
             "names before you decide: a doubt you did not check is not an answer. Reply with the first line being exactly one of: BUG, REGRESSION, COVERED #<number> (an open story "
             "already covers it), or NOT A BUG. A feature, cleanup, refactor or new gate is NOT A BUG. For BUG or REGRESSION write the story after the first line: " + STORY_ASK
             + " For the other answers give one sentence why. " + agent_loop.VERDICT_FIRST + "\n\n{task}{tail}")
# A slowdown: a rise the kept rows confirm is read once, after the failures, and reaches the owner with a proposed fix.
RISE_BRIEF = ("You are a fresh reader of one confirmed slowdown in a repo's run log: a rise in time or token use, or a fall in first-time passes. Read it against this checkout "
              "with Read, Grep and Glob, and change nothing. You run no git command, so the commits and their changed-line counts are given. Rule each of these in or out "
              "before you decide: the recent stories were harder or did more work, a model changed, the computer was busier, or a change meant to do this. Reply with the "
              "first line being exactly one of: REGRESSION (you found a cause that code or a setting can change), COVERED #<number> (an open story already covers the cause), "
              "or NOT A BUG (one of those accounts for the rise, or you found no such cause). After REGRESSION write a line `Proposed fix: <the cause and the smallest fix, "
              "one sentence>`, then the story: " + STORY_ASK + " For the other answers give one sentence why. " + agent_loop.VERDICT_FIRST + "\n\n{task}{tail}")
# A scheduled task's rise is read the same way, but a task names no repo, so it reaches the owner with no story.
TASK_BRIEF = ("You are a fresh reader of one confirmed rise in the tokens a scheduled task uses per run. You get both sets of its runs with their tokens and models, "
              "and the task's instructions, which you judge and never carry out. Read what they name with Read, Grep and Glob, and change nothing. Rule each of these "
              "in or out before you decide: the recent runs found more work, a model changed, or a change meant to do this. Reply with the first line being exactly "
              "one of: REGRESSION (you found a cause that the instructions, code or a setting can change), or NOT A BUG (the recent runs found more work, an intended "
              "change accounts for the rise, or you found no such cause). After REGRESSION write a line `Proposed fix: <the cause and the smallest fix, one "
              "sentence>`. For NOT A BUG give one sentence why. " + agent_loop.VERDICT_FIRST + "\n\n{task}{tail}")


def seen_path() -> Path:
    return failure_log.home() / "bug-seen.json"


def read_seen() -> dict:
    """bug-seen.json: {'created': stamp, 'seen': {signature: entry}}. It is made on the first read, so the first run reads only what was written after it."""
    try:
        data = json.loads(seen_path().read_text(encoding="utf-8"))
        if isinstance(data.get("seen"), dict):
            return data
    except (OSError, ValueError, AttributeError):
        pass
    return {"created": failure_log.stamp(), "seen": {}}


def run_candidates(rows: list[dict], repo: str = "") -> list[dict]:
    """Stopped rows of the run log that a crash, a fatal stop or a refused close wrote, for REPO's drain when it is named. A failed test, a cap, a held review, a policy stop and the usage limit never match.
    Three or more different stories stopped by one landing refusal kind are one candidate for that kind. Its gate is OliverCode's code, so it is the maintainer's."""
    stopped = [r for r in rows if (not repo or r.get("repo") == repo) and r.get("stage") == "stopped"]
    kinds: dict[str, dict] = {}
    for r in stopped:
        if m := LANDING.match(str(r.get("reason") or "")):
            kinds.setdefault(m.group(1), {})[r.get("story")] = r  # the story's latest refusal of each kind
    crashes = [{"sig": signature("drain", r["reason"]), "at": r.get("at", ""), "branch": "", "own": bool(OWN_CRASH.match(r["reason"])),
                "text": f"A drain stopped story {r.get('story')}: {public_text(r['reason'], 500)}"}
               for r in stopped if CRASH.match(str(r.get("reason") or ""))]
    refusals = [{"sig": signature("landing", k), "at": max(r.get("at", "") for r in s.values()), "branch": "", "own": True,
                 "text": f"{len(s)} stories stopped with the landing refused for RESULT {k}:\n" + "\n".join(f"- {n}: {public_text(r['reason'], 500)}" for n, r in s.items())}
                for k, s in kinds.items() if len(s) >= 3]
    return crashes + refusals


def hook_candidates(repo: str = "") -> list[dict]:
    return [{"sig": signature("hook", reason), "at": when, "branch": "", "own": True, "text": f"A guard raised and failed open: {public_text(reason, 500)}"}
            for when, where, gate, reason in failure_log.entries() if gate == "hook-crash" and (not repo or where == repo)]


def ci_candidate(slug: str, gh, branch: str = "staging") -> dict | None:
    """The newest completed CI run on the repo's engine branch when it failed, keyed by its failing job and step."""
    run = failed_ci_run(slug, gh, branch)
    if not run:
        return None
    bad = next((j for j in api_json(gh, f"repos/{slug}/actions/runs/{run['id']}/jobs").get("jobs") or [] if j.get("conclusion") == "failure"), {})
    step = next((s.get("name") for s in bad.get("steps") or [] if s.get("conclusion") == "failure"), "")
    key = f"{slug} {bad.get('name', 'unknown')} / {step or 'unknown'}"
    log = gh([f"repos/{slug}/actions/jobs/{bad['id']}/logs"]) if bad.get("id") else None
    tail = "\n".join(public_text(line, 500) for line in log.stdout.splitlines()[-LOG_LINES:]) if log and log.returncode == 0 else ""  # a line keeps its own break, so the scrubbed log still reads as lines
    return {"sig": signature("ci", key), "at": run.get("created_at", ""), "branch": branch,
            "text": f"CI on {branch} failed ({run.get('html_url', '')}).\n- Job: {bad.get('name', 'unknown')}\n- Failing step: {step or 'unknown'}\n\n"
                    f"The last {LOG_LINES} lines of the job's log:\n{tail or '(the log could not be read)'}"}


def parse(text: str) -> tuple[str | None, str]:
    """(answer, rest) from the reader's reply: 'bug', 'regression', 'covered #N' or 'not a bug', and the text after the verdict line. None when the reply gives no verdict."""
    word, rest = agent_loop.verdict_line(text, r"bug|regression|covered\b[^#]*#\d+|not a bug")
    if not word:
        return None, rest
    if word.startswith("covered"):
        return "covered " + re.search(r"#\d+", word).group(0), rest
    return next((a for a in ("bug", "regression") if word.startswith(a)), "not a bug"), rest


def verdict_word(answer: str) -> str:
    return "not a bug" if answer == "not a bug" else answer.split()[0]


def format_failure(problems: list) -> str:
    return f"the story fails the format check ({', '.join(part for part, _ in problems)})"


def story_text(rest: str, candidate: dict, epic: int, repairs: str, home: str = "") -> tuple[str, str]:
    """(title, body): the reader's story with the lines the runner owns: the second-opinion result, a Fit line when the reader wrote none,
    Epic, Blocked by, the Home line HOME, the Repairs line REPAIRS and Priority, P1 for CI on the engine branch and for a slowdown, and P2 otherwise."""
    title = re.search(r"^Title:\s*(.+)$", rest, re.M)
    body = re.sub(r"^(?:Title:|[ \t*-]*Repairs:).*\n?", "", rest, flags=re.M).strip()
    body = re.sub(r"^(\W*Existing coverage checked:.*)$", r"\1 Second opinion skipped: bug intake's one fresh reader wrote this story.", body, count=1, flags=re.M)
    if not re.search(r"^\W*Fit:", body, re.M):
        body += "\n\nFit: the smallest change at the root cause, in the code that exists."
    tail = (f"\n\nEpic: #{epic}\nBlocked by: none.\n{home}\n{repairs}\nPriority: {'P1' if candidate['branch'] or 'series' in candidate else 'P2'}."
            f"\n\nFound by bug intake ({candidate['sig']}):\n{candidate['text']}\n")
    return (title.group(1).strip() if title else "Fix a failure OliverCode found")[:120], body + tail


def repaired_by(repo: Path, rest: str) -> str:
    """The Repairs line for a story whose Root cause function is in REPO: the story named in the subject of the newest commit that changed that function.
    shortcut: the newest commit that changed the function stands for the one that introduced the fault, upgrade to blame on the faulty line when a reader gives one."""
    named = root_cause(rest)
    if not named:
        return "Repairs: none found, because the story names no Root cause function."
    subject = gitfiles.out(repo, "log", "-n", "1", "-s", "--format=%s", f"-L:{named[1].split('.')[-1]}:{named[0]}")
    number = re.search(r"\(#(\d+)\)\s*$", subject)
    return f"Repairs: #{number.group(1)}" if number else "Repairs: none found, because the newest commit that changed the function names no story."


def own_code(root: Path, rest: str) -> bool:
    """True when the story's Root cause line names a file of OliverCode's own checkout, which a drain of another repo does not hold."""
    m = re.search(r"^Root cause:\s*`?([^\s`:]+)", rest, re.M)
    if not m or agent_loop.is_engine_repo(root):
        return False
    path = Path(m.group(1))
    if path.is_absolute():
        return OC_ROOT in path.parents and root not in path.parents
    return (OC_ROOT / path).exists() and not (root / path).exists()


ROOT_CAUSE = re.compile(r"^\W*Root cause:\s*`?([^\s`:]+)::([\w.]+)", re.M)


def root_cause(rest: str) -> tuple[str, str] | None:
    """(file, function) the story's Root cause line names, or None when it names none."""
    m = ROOT_CAUSE.search(rest)
    return m.groups() if m else None


def rewrite_ask(root: Path, rest: str) -> str:
    """What to tell the reader when its story's Root cause function was repaired twice in the last 30 days and the story is no rewrite, else ''."""
    cause = root_cause(rest)
    if not cause:
        return ""
    path, function = cause
    from check_story_format import needs_rewrite  # noqa: PLC0415
    count = needs_rewrite(OC_ROOT if own_code(root, rest) else root, path, function.split(".")[-1], rest)
    return (f"\n\nYour story's root cause, {function} in {path}, was repaired {count} times in the last 30 days. Write the story again as a rewrite "
            "of the whole job it does, with a line `Rewrite: <the job, whole>`, and not as a smaller patch.") if count else ""


def closed_at(slug: str, number: int, gh) -> str:
    """When GitHub closed the issue, or '' when it is open or cannot be read."""
    return api_json(gh, f"repos/{slug}/issues/{number}").get("closed_at") or ""


def bugs(root: Path = OC_ROOT, gh=None, read=agent_loop.review, now: datetime.datetime | None = None, say=print) -> int:
    """Read the new candidates (a drain stop, red CI on staging, a hook crash, then a confirmed rise) with a fresh reader and file a story for each bug or regression.
    Returns how many stories were filed.
    A repo OliverCode may not write in (refused) gets one line on stderr, and nothing is read, sent or recorded.
    A signature already in bug-seen.json starts no reader: a covered, not-a-bug or filed one is skipped, a recurrence of a closed story reopens it, and a held bug is filed.
    A bug is held when the daily cap is spent, its repo names no errorEpic, or its errorEpic is deleted. A closed epic still takes the bug.
    The last two are said once per repo, with the key and the file. An epic that cannot be read is held and not said.
    On a user's install an OliverCode checkout is never read or filed in, a guard or runner crash starts no reader, and a bug the reader
    places in OliverCode's code is filed nowhere.
    A rise is read once until it recovers, never reopens a story and is never held: its one owner line carries the proposed fix and the story, or why
    none was filed. Nothing is recorded for it when the reader gives no verdict or GitHub cannot be read.
    A scheduled task's rise is read once across all repos and files no story: its line carries the proposed fix and says why.
    A slow test run is one such rise, so the slowdown rule of slowdowns.py is the only one that says validation is slower than usual. bug-seen.json is written even when a GitHub call raises, so a story filed before it is never filed twice."""
    from check_story_format import check_body, home_for  # noqa: PLC0415
    from log_action import own_people  # noqa: PLC0415
    from lib import cmd_status  # noqa: PLC0415  local: cmd_status loads the modules that import this one
    maintainer = is_maintainer()
    if not maintainer and engine_checkout(root):
        return 0
    if not has_backlog_config(root):
        say(f"Bug intake files nothing for {root.name}: it has no docs/backlog-config.json.")
        return 0
    cfg = backlog_config(root)
    slug = f"{cfg['repoOwner']}/{cfg['repoName']}"
    gh = gh or gh_api
    asked: dict = {}
    if refused(slug, root, gh, asked):
        return 0
    rows = agent_loop.run_log_rows()
    branch = agent_loop.default_branch(root)
    opened = open_issues.fetch(slug)
    data = read_seen()
    seen, today = data["seen"], (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y-%m-%d")
    open_numbers = {i["number"] for i in opened or []}
    filed = sum(1 for e in seen.values() if e.get("filed_on") == today)
    told: set[Path] = set()  # repos this run already asked for an errorEpic

    def file_entry(entry: dict) -> str | None:
        """None once the entry's story is filed, else why it is not: '' while its epic cannot be read."""
        nonlocal filed
        where = Path(entry.get("repo") or root)
        if not has_backlog_config(where):
            return f"{where} has no backlog config"  # a held bug whose repo was deleted or moved waits and never stops the run
        if not maintainer and engine_checkout(where):
            return "this install files nothing for OliverCode's own code"  # held from before this install was a user's, so it waits
        found = epic_of(where, root, gh, asked=asked)
        if not found or found[2] not in ("open", "closed"):  # held: a deleted epic is said once per repo, an unreadable one is held silently
            deleted = bool(found) and found[2] == "deleted"
            if not deleted and isinstance(backlog_config(where).get("errorEpic"), int):
                return "" if found else f"{where} has no origin to file in"
            config = where / (BACKLOG_CONFIG if (where / BACKLOG_CONFIG).is_file() else LOCAL_BACKLOG_CONFIG)
            why = (f"its errorEpic #{found[1]} is deleted: set the errorEpic key, to an open epic's issue number, in {config}" if deleted else
                   f"no epic to file it under: add the errorEpic key, set to an epic's issue number, to {config}")
            if where not in told:
                told.add(where)
                say(f"Bug intake has a bug to file and {why}.")
            return why
        body = entry["body"].replace("\n\nEpic: #0\n", f"\n\nEpic: #{found[1]}\n")
        if filed >= DAILY_CAP:
            return f"the day's limit of {DAILY_CAP} filed stories is spent"
        if not (n := file_story(found[0], where, entry["title"], body, gh, fields=entry.get("fields"))):
            return "GitHub did not create the issue"
        entry.update(story=n, filed_on=today, body=body)
        filed += 1
        return None

    def draft(c: dict, rest: str, where: Path) -> dict:
        """The entry fields of the reader's story for repo WHERE, whose epic is #0 until that repo names an errorEpic."""
        found = epic_of(where, root, gh, asked=asked)
        cause = root_cause(rest)
        home = home_for(cause[0], where) if cause else ""
        title, body = story_text(rest, c, found[1] if found and found[2] in ("open", "closed") else 0, repaired_by(where, rest), home)
        return {"repo": str(where), "title": title, "body": body}

    def format_problems(entry: dict) -> list:
        return check_body(entry["body"], files=True, root=Path(entry["repo"]), fit=True, home=True)

    def report_slowdown(c: dict, answer: str, rest: str) -> bool:
        """Record a read rise and queue its one owner line, unless the reader explained it. True when a story was filed."""
        series = c["series"]
        before, recent = sides(series["points"], series["newest"])
        then, latest = middle(before, series["floor"]), middle(recent, series["floor"])
        entry = {"verdict": verdict_word(answer), "at": c["at"], "then": then, "now": latest, "reason": rest}
        created = False
        stated = CAUSE.search(rest)
        fix = cmd_status.safe(stated[1] if stated else rest or "none given", 400)
        if "task" in series:
            if answer != "not a bug":
                queue_slowdown(slug, series, then, latest, f"No story was filed, since a task names no repo to file under. Proposed fix: {fix}")
        elif answer.startswith("covered"):
            number = int(answer.split("#")[1])
            comment = f"body=A confirmed slowdown this story covers ({c['sig']}):\n{c['text']}"
            if number not in open_numbers or gh(["-X", "POST", f"repos/{slug}/issues/{number}/comments", "-f", comment]).returncode:
                return False
            entry["story"] = number
            queue_slowdown(slug, series, then, latest, f"Open story #{number} covers it. {cmd_status.safe(rest, 300)}")
        elif answer != "not a bug":
            where = OC_ROOT if own_code(root, rest) else root
            if where == OC_ROOT and not maintainer:
                why = "the cause is in OliverCode's own code, which this install files nothing for"
            else:
                story = draft(c, rest, where)
                if problems := format_problems(story):
                    why = format_failure(problems)
                else:
                    why = file_entry(story)
                    if why == "":
                        return False  # GitHub could not be read, so a later run reads the rise again
            if why is None:
                created, entry["story"], entry["filed_on"] = True, story["story"], story["filed_on"]
                if where == root:
                    open_numbers.add(entry["story"])  # a later rise this run finds it open
                else:
                    entry["repo"] = str(where)  # its number is that repo's, so later runs read its state there
                outcome = f"Filed as story {'' if where == root else agent_loop.origin_of(where)}#{story['story']}."
            else:
                entry["not_filed"] = why  # no body is kept, so the held loop never files it after the line has said why
                outcome = f"No story was filed: {why}."
            queue_slowdown(slug, series, then, latest, f"{outcome} Proposed fix: {fix}")
        if "story" not in entry:  # a story from an earlier reading may still be open, so it stays on record
            entry.update({k: v for k, v in seen.get(c["sig"], {}).items() if k in ("story", "repo")})
        seen[c["sig"]] = entry
        return created

    if opened is None:  # GitHub is held or unreadable, so the next run reads again
        return 0
    new = 0
    try:
        for entry in seen.values():  # a held bug waits in bug-seen.json for the next day or for its repo's errorEpic
            if entry["verdict"] in ("bug", "regression") and not entry.get("story") and "body" in entry:
                new += file_entry(entry) is None
        rises = []
        # shortcut: two bug intakes at once can each read one new task rise, lock bug-seen.json when that is seen
        for what, check in ((slug, lambda: slowdowns(slug)), ("the scheduled tasks", task_slowdowns)):
            try:
                series, found = check()
                close_recovered(seen, series)
                rises += found
            except (OSError, ValueError) as exc:  # said on stderr, which the daily job keeps, and the rest is still read
                print(f"bug intake: the slowdown check for {what} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        ci = ci_candidate(slug, gh, branch)
        reads = 0
        for c in [*run_candidates(rows, root.name), *hook_candidates(root.name), *([ci] if ci else []), *rises]:
            entry, slow = seen.get(c["sig"]), "series" in c
            if slow:
                if entry and not entry.get("recovered"):
                    continue  # one rise, one report: it reopens no story
            elif c["at"] < data["created"]:
                continue  # written before bug-seen.json was made, so it is never read
            elif c.get("own") and not maintainer:
                continue
            elif entry:
                if entry.get("story") and c["at"] > entry.get("at", ""):
                    mine = agent_loop.origin_of(Path(entry["repo"])) if "repo" in entry else slug  # a story filed in another origin reopens there
                    stamp = closed_at(mine, entry["story"], gh) if "repo" in entry or entry["story"] not in open_numbers else ""
                    if stamp and c["at"] > stamp:  # a failure from before the story closed is the one it fixed, so it stays closed
                        if not gh(["-X", "PATCH", f"repos/{mine}/issues/{entry['story']}", "-f", "state=open"]).returncode:  # a refused reopen keeps at, so the next run retries it
                            gh(["-X", "POST", f"repos/{mine}/issues/{entry['story']}/comments", "-f", f"body=This failure came back ({c['sig']}):\n{c['text']}"])
                            entry["at"] = c["at"]
                continue
            if reads >= MAX_READS:
                break
            scheduled = slow and "task" in c["series"]
            task = scheduled_task(c) if scheduled else slowdown_task(root, c) if slow else f"The failure:\n{c['text']}"
            if task is None:
                what, why = ((f"scheduled task {c['series']['task']}", "its SKILL.md could not be read") if scheduled
                             else (slug, "git could not read the landed commits"))
                print(f"bug intake: a slowdown in {what} was not read, because {why}", file=sys.stderr)
                continue
            reads += 1
            titles = "\n".join(f"- #{i['number']} {i.get('title', '')}" for i in opened if own_people(i))  # outside text never reaches the reader
            stories = "" if scheduled else f"\n\nThe open stories:\n{titles}"
            prompt, brief = f"{task}\n\nOliverCode's own code is at {OC_ROOT}.{stories}\n", TASK_BRIEF if scheduled else RISE_BRIEF if slow else BUG_BRIEF
            reply = read(prompt, root, "bug-intake", "", brief=brief, say=say)
            if reply["verdict"] == "none":
                continue  # no answer, so nothing is recorded and the next run reads it again
            answer, rest = parse(reply["text"])
            if answer is None:
                continue  # the reader gave no verdict, so nothing is recorded and the next run reads it again
            if answer in ("bug", "regression") and (ask := rewrite_ask(root, rest)):
                again = read(prompt + ask, root, "bug-intake", "", brief=brief, say=say)
                if again["verdict"] != "none" and parse(again["text"])[0] in ("bug", "regression"):
                    answer, rest = parse(again["text"])  # a reader that gives no rewrite story leaves the first one
            if slow:
                new += report_slowdown(c, answer, rest)
                continue
            entry = seen[c["sig"]] = {"verdict": verdict_word(answer), "at": c["at"]}
            if answer.startswith("covered"):
                number = int(answer.split("#")[1])
                if number in open_numbers:  # a closed story gets no comment and is not recorded
                    entry["story"] = number
                    gh(["-X", "POST", f"repos/{slug}/issues/{number}/comments", "-f", f"body=Another occurrence of a failure this story covers ({c['sig']}):\n{c['text']}"])
                else:
                    del seen[c["sig"]]  # the next run reads it again, and a recurrence reopens the closed story or files a new one
            elif answer != "not a bug":
                where = OC_ROOT if own_code(root, rest) else root
                if where == OC_ROOT and not maintainer:
                    continue  # the verdict stays recorded, so it is not read again, and no story is written for it
                drafted = draft(c, rest, where)
                if problems := format_problems(drafted):
                    stated = CAUSE.search(rest)  # the verdict stays and no body is kept, so the held loop never files it
                    entry.update(reason=rest, not_filed=format_failure(problems))
                    cause = cmd_status.safe(stated[1] if stated else rest or "none given", 400)
                    cmd_owner.add("bug-intake", f"Bug in {slug}: {cmd_status.safe(c['text'], 160)}. No story was filed: {entry['not_filed']}. Root cause: {cause}",
                                  key=c["sig"])
                    continue
                entry.update(drafted)
                new += file_entry(entry) is None
    finally:
        old = failure_log.stamp(((now or datetime.datetime.now(datetime.timezone.utc)) - datetime.timedelta(days=SEEN_DAYS)).timestamp())
        for sig in [k for k, e in seen.items() if not e.get("story") and not e.get("body") and "then" not in e and isinstance(e.get("at"), str) and e["at"] < old]:
            del seen[sig]  # a record that old (not-a-bug, covered or unfiled) only costs one more read if the failure comes back
        try:
            failure_log.write_private(seen_path(), json.dumps(data, indent=1))
        except OSError:
            pass
    return new
