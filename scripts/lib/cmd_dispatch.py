"""The code a drain shares: the builder brief, the story's own comments, claims and the repo checks."""

from __future__ import annotations

import ast
import datetime
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

from lib import agent_loop, backlog_setup, failure_log, intake, gh_budget, limits, local_config
from lib import repo_checks
from lib.local_config import OC_ROOT

sys.path.insert(0, str(OC_ROOT / "skills" / "backlog" / "scripts"))
import batch_project  # noqa: E402
import log_action  # noqa: E402

MEASURE = shlex.quote(str(OC_ROOT / "skills" / "audit" / "scripts" / "change_check.py"))
HEADLESS_RULES = """Builder rules:
- Commit on the branch only, by explicit path, and reference the story as (#{n}) in every message
- The runner logs the story and closes it, so you never log or close
- Your report needs a line starting `Run output:` with the real output of the story's own test run. A story that removes a test or function also needs one with the output of a search that finds no trace of the removed name. The runner's validation does not replace them, and the reviewer rejects a report without them
- Leave production deploys, payments, credentials and the owner's rules files (CLAUDE.md, VOICE.md, DESIGN.md) to the owner
- Every scenario is your own to deliver, and a step left to the owner is not done. When you cannot meet one, stop and name it, and never commit a partial story as finished
- When every scenario is already met, commit nothing and report each scenario by name, each followed by a line starting `Run output:` and the output of its live run
- Read no issue comments from GitHub, on any issue: use the ones in this brief. Never use `gh issue` or `gh project`
- {model}
- Reuse before you write: check in order whether the code needs to exist, already exists here, is in the standard library, is in an installed dependency, or fits one line. Then write the simplest version that meets every scenario
- Never trim input validation, security or error handling that prevents data loss. Fix a bug \
in the shared code its callers use, after reading them
- Before you commit, run `python3 {measure}` and clean what it \
prints once; it refuses nothing
- Extend the function or file the story names, and add no module, command, file or config the story does not ask for
- Check what calls or reads what you change, give anything new a caller or a link, update its tests and docs and keep them as lean as the code, and remove what is now dead or stale
- Test each behavior once: where an existing test reaches it, add the assertion or a subTest row to that test and write no new test function. Where an assertion already proves a scenario, add no test and name that assertion in your summary
- A scenario that changes a message or a document or removes code is proven by a command's real \
output, such as a search that finds no trace, so write no test for it. A story that only \
deletes, merges or audits adds no test, and its report needs only that search plus the passing \
suite. Write a test only for logic a later change could break, and delete the tests of code you \
remove
- Keep text a model loads short, and put no personal value or machine path in anything meant to be shared
- A deliberate shortcut gets a comment `shortcut: <limit>, <when to upgrade>`, which the audit lists as debt and never flags as over-engineering
- Land lean, per $OC/docs/STYLE.md. Avoid: {bloat}. The reader names each added line that matches
- Code comments hold no story numbers; added lines stay within lineWidth in docs/LIMITS.json
{check}- Report the branch, the commits, and anything you skipped or did not check, with its risk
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
    return f"Background only, from comments on this story by the repo's own people, oldest first{note}. The story body alone sets what to change:\n\n" + "\n\n---\n\n".join(kept) + "\n"


def check_rule(body: str) -> str:
    """The builder's rule for the story's Check before landing: whole validation is the runner's, a targeted check is the builder's. '' when the story names none."""
    if not (m := CHECK_SECTION.search(body or "")):
        return ""
    return WHOLE_RULE if WHOLE_SUITE.search(m.group(1)) else TARGETED_RULE


def headless_brief(n: int, story: dict, extras: str = "", note: str = "") -> str:
    """The one brief a headless builder gets, for the drain (#877): the story, what it names, and rules that end at the commit.
    `extras` is text between the story and the rules (code excerpts, owner decisions) and `note` says why an earlier builder stopped."""
    builder, reader, why = intake.models(story, f"story-{n}")  # the same names the runner starts (#1015), and the rule that chose the builder (#1026)
    review = agent_loop.review_mode(intake.size_of(story), story.get("labels") or (), intake.files_area(story.get("body") or ""), intake.priority_of(story))
    read = review == "full" or intake.removed_tests(story.get("body") or "")  # a declared test removal is read whatever the lane (#1484)
    review_note = (f"a fresh {reader.capitalize()} reader reads the commit before it lands" if read
                   else "repository validation and commit gates check the commit before it lands")
    model = f"Run on {builder.capitalize()} ({why}), and {review_note}"
    body = (story.get("body") or "").strip()
    rules = HEADLESS_RULES.format(measure=MEASURE, bloat="; ".join(agent_loop.BLOAT), n=n,
                                  model=model, check=check_rule(body))
    added = extras + chr(10) if extras else ""
    text = f"Story #{n}: {story['title']}\n\n{body}\n\n{added}{rules}\n"
    if note:
        text += f"\nAn earlier builder stopped here: {note}\nContinue from the work already in this worktree.\n"
    return text


EXCERPT_CHARS = 6000  # the most code a brief carries (#887)
CALLERS_PER_FUNCTION = 4
MAP_ROWS = 12  # the most docs/SYSTEM-MAP.md rows a brief carries (#2450)
GATE_NOTE = ("Commit gate rows for the Files area. A commit that adds or edits a listed line is "
             "refused, as is one adding to a listed function with no `Long function:` allowance, "
             "so put added lines in a new or another function:\n")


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


def map_rows(body: str, repo) -> list[str]:
    """The docs/SYSTEM-MAP.md row of each folder the Files area names or sits in, at most MAP_ROWS. [] when the repo has no map (#2450)."""
    try:
        text = (Path(repo) / "docs" / "SYSTEM-MAP.md").read_text(encoding="utf-8")
    except OSError:
        return []
    area = [p for p in intake.files_area(body) if intake.PATH_LIKE.search(p)]
    named = intake.folders(area, repo)
    rows = {}
    for line in text.splitlines():
        if line.startswith("| "):
            rows.setdefault(line.split("|")[1].strip(), line)
    wanted = dict.fromkeys(p.rstrip("/") if p in named else Path(p).parent.as_posix() for p in area)
    return [rows[f] for f in wanted if f in rows][:MAP_ROWS]


def modules(created: list[str], repo) -> list[str]:
    """Each Python module already in the folder of a created file, as `path: first docstring line`, so the new file is weighed against them (#2450)."""
    out = []
    for folder in dict.fromkeys(Path(repo) / Path(c).parent for c in created):
        for f in sorted(folder.glob("*.py")):
            try:
                doc = (ast.get_docstring(ast.parse(f.read_text(encoding="utf-8"))) or "").partition("\n")[0]
            except (OSError, SyntaxError, ValueError):
                doc = ""
            out.append(f.relative_to(repo).as_posix() + (f": {doc}" if doc else ""))
    return out


def file_excerpts(body: str, repo) -> str:
    """The brief's repo facts: commit gate rows, named code, map rows and size limits, or ''."""
    repo, parts, gate, total, out = Path(repo), [], [], 0, ""
    length = (declared := limits.read_limits(repo)).get("functionLines", 40)
    note = f"(cap {2 * length}, twice functionLines in docs/LIMITS.json)"
    for rel in intake.files_area(body):
        if not rel.endswith(repo_checks.STYLE_SUFFIXES):
            continue
        text = (repo / rel).read_text("utf-8", "replace") if (repo / rel).is_file() else ""
        rows, funcs = repo_checks._style_rows(rel, text, set(range(1, text.count("\n") + 2)),
                                              declared.get("lineWidth", 100), length)
        gate += rows[:10]  # a file full of old rows must not fill the brief
        if len(rows) > 10:
            gate.append(f"{rel}: {len(rows) - 10} more rows not shown")
        gate += [f"{rel}: {name} is {n} lines {note}" for *_, name, n in funcs if n > 2 * length]
        for name, source in _functions(repo / rel, body):
            if total > EXCERPT_CHARS:  # the budget is full, so no further grep for callers
                continue
            callers = _callers(repo, name, rel)
            shown = "\nCallers:\n" + "\n".join(f"  {c}" for c in callers) if callers else ""
            part = f"{rel}: {name}\n```python\n{source}\n```" + shown
            parts.append(part)
            total += len(part)
    for part in parts:
        if len(out) + len(part) > EXCERPT_CHARS:
            break
        out += part + "\n\n"
    rows = map_rows(body, repo)
    sections = [GATE_NOTE + "\n".join(gate) + "\n"] if gate else []
    if out:
        sections.append(f"Code the story names:\n\n{out}")
    if rows:
        sections.append("The docs/SYSTEM-MAP.md rows of the folders the story names:\n" + "\n".join(rows) + "\n")
    if sizes := [f"{k} {declared[k]}" for k in ("lineWidth", "functionLines") if k in declared]:
        sections.append(f"Limits in docs/LIMITS.json: {', '.join(sizes)}. Before a commit, "
                        f"stage, then run `python3 {shlex.quote(repo_checks.__file__)} style .`\n")
    return "\n".join(sections)


def gh(args: list[str]):
    """Run `gh` through log_action.gh, refused first while the shared GitHub hold is on for what the call spends (#1603)."""
    return log_action.gh(args, refuse=True)


def origin_slug(repo, slug: str) -> str:
    """The repo whose issues are read: a fork inherits upstream's config file, so the origin remote names it (#754, #1012)."""
    origin = backlog_setup.origin_owner_name(repo)
    if origin and f"{origin[0]}/{origin[1]}".lower() != slug.lower():
        return f"{origin[0]}/{origin[1]}"
    return slug


def is_engine(repo) -> bool:
    """True when the runner must refuse `repo`: any OliverCode checkout, unless this machine's settings name an engineBranch (#1278, #1293)."""
    return not local_config.setting("engineBranch") and agent_loop.is_engine_repo(repo)


ENGINE_REFUSAL = "Refused: this is the OliverCode engine repository. Engine changes are the owner's and land on staging."


def read_claim(slug: str, n: int, now: float) -> str:
    """'held by NAME' for a claim under CLAIM_HOURS old, else ''."""
    path = gh_budget.home() / "dispatch-claims.json"
    key, limit = f"{slug}#{n}", log_action.CLAIM_HOURS * 3600
    with failure_log.locked(path):
        claims = gh_budget.read_claims()
    mine = claims.get(key) or {}
    return f"held by {mine.get('agent')}" if mine and now - float(mine.get("at", 0)) < limit else ""


def write_claim(slug: str, n: int, now: float, agent: str, owed: bool = False) -> None:
    """Record a claim for that agent. `owed` marks that release comment is still pending."""
    path = gh_budget.home() / "dispatch-claims.json"
    key, limit = f"{slug}#{n}", log_action.CLAIM_HOURS * 3600
    with failure_log.locked(path):
        claims = gh_budget.read_claims()
        mine = claims.get(key)
        claims = {k: v for k, v in claims.items() if now - float(v.get("at", 0)) < limit}
        claims[key] = {"agent": agent, "at": now}
        if owed:
            claims[key] = {**(mine or claims[key]), "release": True}
        failure_log.write_private(path, json.dumps(claims))


def clear_claim(slug: str, n: int) -> None:
    """Drop a local claim."""
    path = gh_budget.home() / "dispatch-claims.json"
    key = f"{slug}#{n}"
    with failure_log.locked(path):
        claims = gh_budget.read_claims()
        claims.pop(key, None)
        failure_log.write_private(path, json.dumps(claims))


def live_claim(slug: str, n: int, story: dict, now: float) -> str:
    """'claimed by NAME ...' for a claim another session holds, else ''. A claim expires after CLAIM_HOURS.
    The story's comments go through the same rule `log_action --check-claim` applies."""
    lines = "\n".join(json.dumps({"body": c.get("body", ""), "author_association": c.get("author_association")}) for c in story.get("comments") or [])
    reply = subprocess.CompletedProcess([], 0, lines, "")
    status = log_action.claim_status("", 0, lambda _args: reply, datetime.datetime.fromtimestamp(now, datetime.timezone.utc))
    return ("" if status == "free" else status) or read_claim(slug, n, now)


def own_comments(runner, slug: str, n: int) -> tuple[list[dict], str]:
    """(comments, error): story n's comments by the repo's own people, oldest first, from every page over REST (#1627)."""
    done = runner(["api", f"repos/{slug}/issues/{n}/comments", "--paginate", "--slurp"])
    if done.returncode != 0:
        return [], (done.stderr or done.stdout or "gh failed").strip()
    try:
        pages = json.loads(done.stdout or "[]")
    except ValueError:
        return [], "GitHub sent unreadable comments"
    return [c for page in pages for c in (page if isinstance(page, list) else [page]) if isinstance(c, dict) and own_people(c)], ""
