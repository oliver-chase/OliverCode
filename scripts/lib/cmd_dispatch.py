"""Launcher command `dispatch`: build one board story headless, through the same `work_story` that `drain` uses.

`olivercode dispatch N [--from SID] [--dry-run]` reads the story, refuses a closed or claimed story or a busy machine, claims it and builds it in one fresh headless session. The runner validates the commit,
lands it, comments, closes the story and releases the claim, exactly as a drain does.
"""

from __future__ import annotations

import ast
import datetime
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from lib import agent_loop, backlog_setup, failure_log, intake, gh_budget, local_config, open_issues, run_lock
from lib.cli import flags
from lib.local_config import OC_ROOT
from lib.placement import config as placement_config

sys.path.insert(0, str(OC_ROOT / "skills" / "backlog" / "scripts"))
sys.path.insert(0, str(OC_ROOT / "skills" / "audit" / "scripts"))
import batch_project  # noqa: E402
import log_action  # noqa: E402

USAGE = "Usage: olivercode dispatch N [--from SID] [--dry-run] | olivercode dispatch --plan"
HEADLESS_RULES = """Builder rules:
- Commit on the branch only, by explicit path, and reference the story as (#{n}) in every message
- Commit and stop. The runner validates the commit, lands it with `olivercode land`, logs the story and closes it, so you never validate, land, log or close
- Your report needs a line starting `Run output:` with the real output of the story's own test run. A story that removes a test or function also needs one with the output of a search that finds no trace of the removed name. The runner's validation does not replace them, and the reviewer rejects a report without them
- Leave production deploys, payments, credentials and the owner's rules files (CLAUDE.md, VOICE.md, DESIGN.md) to the owner
- Every scenario is your own to deliver, and a step left to the owner is not done. When you cannot meet one, stop and name it, and never commit a partial story as finished
- When every scenario is already met, commit nothing and report each scenario by name, each followed by a line starting `Run output:` and the output of its live run
- Read no issue comments from GitHub, on any issue: use the ones in this brief. Never use `gh issue` or `gh project`
- {model}. When you wait for a result, end your turn and never poll
- Reuse before you write: check in order whether the code needs to exist, already exists here, is in the standard library, is in an installed dependency, or fits one line. Then write the simplest version that meets every scenario
- Extend the function or file the story names, and add no module, command, file or config the story does not ask for
- Check what calls or reads what you change, give anything new a caller or a link, update its tests and docs and keep them as lean as the code, and remove what is now dead or stale
- Test each behavior once: where an existing test reaches it, add the assertion or a subTest row to that test and write no new test function. Where an assertion already proves a scenario, add no test and name that assertion in your summary
- A scenario that changes a message or a document or removes code is proven by a command's real output, such as a search that finds no trace, so write no test for it. A story that only deletes, merges or audits adds no test, and its report needs only that search plus the passing suite. Write a test only for logic a later change could break
- Keep text a model loads short, and put no personal value or machine path in anything meant to be shared
- A deliberate shortcut gets a comment `shortcut: <limit>, <when to upgrade>`, which the audit lists as debt and never flags as over-engineering
- Land lean. Avoid: {bloat}. The reader names each added line that matches\n{check}- Report the branch and the commits
- Start no session. When you need a decision, choose the option you recommend and write the reason in the commit message"""
CHECK_SECTION = re.compile(r"Check before landing[ \t*:]*\n(.*?)(?=\n[ \t]*\*\*|\n#|\Z)", re.I | re.S)
WHOLE_SUITE = re.compile(r"scripts/validate\.sh|unittest\s+discover|unittest(?:\s+-\w+)*\s*[`\n]|\bpytest(?:\s+-\w+)*\s*[`\n]|\b(?:npm|yarn|make)\s+test\b")
WHOLE_RULE = "- The Check before landing command runs scripts/validate.sh or the whole test suite, which the runner runs after your commit, so skip it and run only the tests of the files you changed\n"
TARGETED_RULE = "- Before you commit, run the Check before landing command the story names\n"
OUTSIDER = "its author is not an owner, member or collaborator of the repo"
COMMENT_CHARS = 6000  # the most comment text a brief carries, apart from the code (#1627)
own_people = log_action.own_people  # one author rule for what a build reads and what holds a claim (#1629)


def comment_section(comments: list[dict]) -> str:
    """The comments of the repo's own people for a builder's brief, oldest first and without claim and release comments, or '' when there are none.
    Past COMMENT_CHARS the oldest are dropped first, a newest one that is over it alone is cut, and the heading says what was left out (#1627)."""
    bodies = [body for c in comments if own_people(c) and (body := (c.get("body") or "").strip()) and not body.startswith(("Claim\n- Session:", "Claim released\n"))]
    if not bodies:
        return ""
    kept = list(bodies)
    while len(kept) > 1 and sum(map(len, kept)) > COMMENT_CHARS:
        kept.pop(0)
    left = [f"the oldest {len(bodies) - len(kept)} left out"] if len(kept) < len(bodies) else []
    if len(kept[-1]) > COMMENT_CHARS:  # only a newest comment that is alone can still be over
        left.append(f"the newest cut to its first {COMMENT_CHARS:,} of {len(kept[-1]):,} characters")
        kept = [kept[-1][:COMMENT_CHARS]]
    note = f" ({' and '.join(left)}, for length)" if left else ""
    return f"Comments on this story by the repo's own people, oldest first{note}:\n\n" + "\n\n---\n\n".join(kept) + "\n"


def check_rule(body: str) -> str:
    """The builder's rule for the story's Check before landing: whole validation is the runner's, a targeted check is the builder's. '' when the story names none."""
    m = CHECK_SECTION.search(body or "")
    if not m:
        return ""
    return WHOLE_RULE if WHOLE_SUITE.search(m.group(1)) else TARGETED_RULE


def headless_brief(n: int, story: dict, agent: str, extras: str = "", note: str = "") -> str:
    """The one brief a headless builder gets, for `dispatch` and `drain` alike (#877): the story, what it names, and rules that end at the commit.
    `extras` is text between the story and the rules (code excerpts, owner decisions) and `note` says why an earlier builder stopped."""
    builder, reader, why = intake.models(story, f"story-{n}")  # the same names the runner starts (#1015), and the rule that chose the builder (#1026)
    review = agent_loop.review_mode(intake.size_of(story), story.get("labels") or (), intake.files_area(story.get("body") or ""), intake.priority_of(story))
    read = review == "full" or intake.removed_tests(story.get("body") or "")  # a declared test removal is read whatever the lane (#1484)
    review_note = (f"a fresh {reader.capitalize()} reader reads the commit before it lands" if read
                   else "repository validation and commit gates check the commit before it lands")
    model = f"Run on {builder.capitalize()} ({why}), and {review_note}"
    body = (story.get("body") or "").strip()
    text = f"Story #{n}: {story['title']}\n\n{body}\n\n{extras + chr(10) if extras else ''}{HEADLESS_RULES.format(bloat="; ".join(agent_loop.BLOAT), n=n, model=model, agent=agent, check=check_rule(body))}\n"
    if note:
        text += f"\nAn earlier builder stopped here: {note}\nContinue from the work already in this worktree.\n"
    return text


EXCERPT_CHARS = 6000  # the most code a brief carries (#887)
CALLERS_PER_FUNCTION = 4


def _functions(path: Path, body: str) -> list[tuple[str, str]]:
    """(name, source) of each function in a Python file whose name the story text mentions."""
    try:
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
    except (OSError, SyntaxError, ValueError):
        return []
    lines = text.splitlines()
    return [(node.name, "\n".join(lines[node.lineno - 1:node.end_lineno])) for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and re.search(rf"\b{re.escape(node.name)}\b", body)]


def _callers(repo: Path, name: str, skip: str) -> list[str]:
    """Up to CALLERS_PER_FUNCTION `file:line: code` lines in the repo that call the function, not counting its own definition."""
    try:
        ran = subprocess.run(["git", "-C", str(repo), "grep", "-n", "-E", rf"(^|[^A-Za-z0-9_]){name}\(", "--", "*.py"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    found = [l for l in ran.stdout.splitlines() if not re.search(rf"def {re.escape(name)}\b", l) and not l.startswith(skip + ":")]
    return found[:CALLERS_PER_FUNCTION]


def file_excerpts(body: str, repo) -> str:
    """The functions the story names in its Files area, with their callers, bounded to EXCERPT_CHARS. '' when the story names none (#887)."""
    repo, parts = Path(repo), []
    for rel in intake.files_area(body):
        if not rel.endswith(".py"):
            continue
        for name, source in _functions(repo / rel, body):
            callers = _callers(repo, name, rel)
            parts.append(f"{rel}: {name}\n```python\n{source}\n```" + ("\nCallers:\n" + "\n".join(f"  {c}" for c in callers) if callers else ""))
    out = ""
    for part in parts:
        if len(out) + len(part) > EXCERPT_CHARS:
            break
        out += part + "\n\n"
    return f"Code the story names:\n\n{out}" if out else ""


def gh(args: list[str]):
    """Run `gh`, refusing first while the shared GitHub hold is on for what the call spends: REST for `gh api` on a REST path, else GraphQL (#1603)."""
    why = gh_budget.refusal("rest" if args[:1] == ["api"] and "graphql" not in args else "graphql")
    if why:
        return subprocess.CompletedProcess(args, 1, "", why)
    return subprocess.run(["gh", *args], capture_output=True, text=True)


def _toplevel() -> Path | None:
    """The git repo the command runs in, or None outside one."""
    done = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return Path(done.stdout.strip()) if done.returncode == 0 and done.stdout.strip() else None


def _no_repo() -> int:
    return _refuse(f"{Path.cwd()} is not inside a git repo, so there is no repo to dispatch for.")


def origin_slug(repo, slug: str) -> str:
    """The repo whose issues are read: a fork inherits upstream's config file, so the origin remote names it (#754, #1012)."""
    origin = backlog_setup.origin_owner_name(repo)
    if origin and f"{origin[0]}/{origin[1]}".lower() != slug.lower():
        return f"{origin[0]}/{origin[1]}"
    return slug


def _parse(argv: list[str]):
    """(story number, --from session, dry run), or None for a usage error."""
    parsed = flags(argv, {"--from"}, {"--dry-run"})
    if not parsed:
        return None
    vals, pos, seen = parsed
    return (int(pos[0]), vals.get("--from", ""), "--dry-run" in seen) if len(pos) == 1 and pos[0].isdigit() and int(pos[0]) > 0 else None


def is_engine(repo) -> bool:
    """True when the runner must refuse `repo`: any OliverCode checkout, unless this machine's settings name an engineBranch (#1278, #1293)."""
    return not local_config.setting("engineBranch") and agent_loop.is_engine_repo(repo)


ENGINE_REFUSAL = "Refused: this is the OliverCode engine repository. Engine changes are the owner's and land on staging."


def _refuse(why: str) -> int:
    print(why if why.startswith("Refused") else f"Refused: {why}")
    return 1


def _claimant(story: dict, now: float) -> str:
    """'claimed by NAME at TIME' for a live claim, else ''; the same rule `log_action --check-claim` applies."""
    lines = "\n".join(json.dumps({"body": c.get("body", ""), "author_association": c.get("author_association")}) for c in story.get("comments") or [])
    reply = subprocess.CompletedProcess([], 0, lines, "")
    status = log_action.claim_status("", 0, lambda _args: reply, datetime.datetime.fromtimestamp(now, datetime.timezone.utc))
    return "" if status == "free" else status


def _local_claim(slug: str, n: int, now: float, write: str = "", clear: bool = False, owed: bool = False) -> str:
    """A claim kept in ~/.olivercode while GitHub holds the comment back: 'held by NAME' for one under CLAIM_HOURS old, else ''.
    `write` records a claim for that agent and `clear` drops it. `owed` with `write` keeps the claim's agent and time and marks that its
    release comment is still to be posted (#1603)."""
    path = gh_budget.home() / "dispatch-claims.json"  # the file read_claims reads
    key, limit = f"{slug}#{n}", log_action.CLAIM_HOURS * 3600
    with failure_log.locked(path):  # read, change and write are one step, so two claimers never overwrite each other
        claims = gh_budget.read_claims()
        if clear:
            claims.pop(key, None)
            failure_log.write_private(path, json.dumps(claims))
            return ""
        if write:
            mine = claims.get(key)
            claims = {k: v for k, v in claims.items() if now - float(v.get("at", 0)) < limit}
            claims[key] = {"agent": write, "at": now}
            if owed:
                claims[key] = {**(mine or claims[key]), "release": True}
            failure_log.write_private(path, json.dumps(claims))
            return ""
    mine = claims.get(key) or {}
    return f"held by {mine.get('agent')}" if mine and now - float(mine.get("at", 0)) < limit else ""


def live_claim(slug: str, n: int, story: dict, now: float) -> str:
    """'claimed by NAME ...' for a claim another session holds, else ''. A claim expires after CLAIM_HOURS."""
    return _claimant(story, now) or _local_claim(slug, n, now)


def read_story(runner, slug: str, n: int) -> tuple[dict, str]:
    """(story, error) read over REST, which spends no GraphQL points: the issue, then its comments."""
    done = runner(["api", f"repos/{slug}/issues/{n}"])
    if done.returncode != 0:
        return {}, (done.stderr or done.stdout or "gh failed").strip()
    try:
        story = json.loads(done.stdout)
    except ValueError:
        return {}, "GitHub sent an unreadable reply"
    if "pull_request" in story:
        return {}, "it is a pull request"
    story["comments"], why = read_comments(runner, slug, n)
    return ({}, why) if why else (story, "")


def read_comments(runner, slug: str, n: int) -> tuple[list[dict], str]:
    """(comments, error) from every page of story n's comments over REST, oldest first."""
    done = runner(["api", f"repos/{slug}/issues/{n}/comments", "--paginate", "--slurp"])
    if done.returncode != 0:
        return [], (done.stderr or done.stdout or "gh failed").strip()
    try:
        pages = json.loads(done.stdout or "[]")
    except ValueError:
        return [], "GitHub sent unreadable comments"
    return [c for page in pages for c in (page if isinstance(page, list) else [page]) if isinstance(c, dict)], ""


def own_comments(runner, slug: str, n: int) -> tuple[list[dict], str]:
    """(comments, error): story n's comments by the repo's own people, oldest first, from every page (#1627)."""
    rows, why = read_comments(runner, slug, n)
    return [c for c in rows if own_people(c)], why


def _plan(repo) -> int:
    """`dispatch --plan`: print the parallel groups, the models, the stories to rewrite and the long waits (#794)."""
    try:
        cfg = local_config.backlog_config(repo)
        opened = open_issues.fetch(f"{cfg['repoOwner']}/{cfg['repoName']}")
        if opened is None:
            return _refuse("the plan was not built: GitHub is held or the read failed, so no issues were read")
        print(intake.render(intake.plan(opened)))
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        return _refuse(f"the plan was not built: {exc}")
    return 0


def command_dispatch(argv: list[str], runner=gh, busy=None, clock=None, repo=None, io=None) -> int:
    if argv == ["--plan"]:
        if not (repo := repo or _toplevel()):
            return _no_repo()
        return _refuse(ENGINE_REFUSAL) if is_engine(repo) else _plan(repo)
    parsed = _parse(argv)
    if not parsed:
        print(USAGE)
        return 1
    n, sid, dry = parsed
    clock = clock or time.time
    if not (repo := repo or _toplevel()):
        return _no_repo()
    if is_engine(repo):
        return _refuse(ENGINE_REFUSAL)
    try:
        cfg = local_config.backlog_config(repo)
        slug = f"{cfg['repoOwner']}/{cfg['repoName']}"
    except (OSError, ValueError, KeyError) as exc:
        return _refuse(f"{repo} has no readable docs/backlog-config.json ({exc}).")
    slug = origin_slug(repo, slug)
    story, why = read_story(runner, slug, n)
    if why:
        return _refuse(f"story #{n} was not read: {why}")
    if story.get("state", "").upper() != "OPEN":
        return _refuse(f"story #{n} is closed.")
    if not own_people(story):
        return _refuse(f"story #{n} is not built: {OUTSIDER}.")
    if not intake.files_area(story.get("body") or ""):
        return _refuse(f"story #{n} names no files area, so it is not dispatched. Rewrite it with a `Files area:` line.")
    if wide := intake.folders(intake.files_area(story.get("body") or ""), repo):
        return _refuse(f"story #{n}'s Files area names the folder {wide[0]}, which would hold every other story back. Rewrite it with the files it changes.")
    if _too_large(story):
        return _refuse(f"story #{n} {_too_large(story)}.")
    agent = sid or "dispatch"
    worktree = placement_config().worktrees / f"{repo.name}-{n}"
    if dry:
        refused = _start_checks(runner, slug, n, story, clock, busy)
        if refused:
            return refused
        print(f"Dry run: story #{n} would build headless in {worktree}, claimed as {agent}. No claim posted.")
        return 0
    from lib import cmd_drain  # drain imports this module, so the import waits until a builder runs
    io = io or cmd_drain.Io(Path(repo), slug, agent, runner)
    pid = os.getpid()
    if not (taken := cmd_drain.take_run(io, slug, f"dispatch {n}" + (f" from {sid}" if sid else ""), [n])):  # one run per repo: a second thread's story joins the running queue (#992)
        return 1 if taken is None else 0
    try:
        with run_lock.Heartbeat(slug, pid, also=getattr(io, "refresh_claims", None)):
            refused = _start_checks(runner, slug, n, story, clock, busy)
            if refused:
                return refused
            code = _build(io, cmd_drain, story, n, worktree)
            while True:
                queued = run_lock.release(slug, pid)  # stories other threads queued meanwhile run next, in priority order
                if not queued:
                    break
                stories = []
                for q in queued:
                    st, why = read_story(runner, slug, q)
                    if why:
                        _refuse(f"story #{q} was not read: {why}")
                    elif not own_people(st):
                        _refuse(f"story #{q} is not built: {OUTSIDER}.")
                    elif st.get("state", "").upper() == "OPEN" and not _too_large(st):
                        stories.append(st)
                for nxt in sorted(stories, key=open_issues.rank):
                    if not live_claim(slug, nxt["number"], nxt, clock()):
                        code = _build(io, cmd_drain, nxt, nxt["number"], placement_config().worktrees / f"{repo.name}-{nxt['number']}") or code
            return code
    finally:
        if left := run_lock.release(slug, pid):  # stories queued after the last release were never run
            error = sys.exc_info()[1]
            cause = f"the run was cut short by {type(error).__name__}" if error else "the start was refused before the queue was worked"
            print(f"Queued stories not run: {', '.join(f'#{q}' for q in left)}. They were skipped because {cause}, so queue them again.")


def _too_large(story: dict) -> str:
    """Why an L or XL story is not built (#1307), or '' when its size allows it."""
    size = intake.size_of(story)
    return f"has Size {size}, so it needs splitting into S and M stories" if size in ("L", "XL") else ""


def _start_checks(runner, slug: str, n: int, story: dict, clock, busy=None) -> int:
    """The refusals before a builder starts: a live claim, or a machine already at its builder limit (#1055). 0 when none applies."""
    claim = live_claim(slug, n, story, clock())
    if claim:
        return _refuse(f"story #{n} is {claim}. Take the next open story.")
    held, limit = (busy or run_lock.building_elsewhere)(slug), local_config.max_builders()
    if held >= limit:
        return _refuse(f"other runs are building {held} stories, which is this machine's limit of {limit} (maxBuilders in olivercode.local.json). Ask again when one lands.")
    return 0


def _build(io, cmd_drain, story: dict, n: int, worktree) -> int:
    io.claim(n)
    io.beat([n])
    closed, _used = cmd_drain.work_story(io, story, cmd_drain.new_state())
    print(f"Story #{n} {'closed' if closed else 'stayed open and is back on Ready; the reason is in its comment'}. Branch story/{n} in {worktree}.")
    return 0 if closed else 1
