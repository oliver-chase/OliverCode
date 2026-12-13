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

from lib import agent_loop, backlog_setup, failure_log, intake, gh_budget, local_config
from lib import repo_checks
from lib.local_config import OC_ROOT

sys.path.insert(0, str(OC_ROOT / "skills" / "backlog" / "scripts"))
import batch_project  # noqa: E402
import log_action  # noqa: E402

MEASURE = shlex.quote(str(OC_ROOT / "skills" / "audit" / "scripts" / "change_check.py"))
HEADLESS_RULES = """Builder rules:
- Reference the story as (#{n}) in every commit message
- The runner logs the story and closes it, so you never log or close
- Leave production deploys, payments, credentials and the owner's rules files (CLAUDE.md, VOICE.md, DESIGN.md) to the owner
- Every scenario is your own to deliver, and a step left to the owner is not done. When you cannot meet one, stop and name it, and never commit a partial story as finished
- When every scenario is already met, commit nothing and report each scenario by name, each followed by a line starting `Run output:` and the output of its live run
- Read no issue comments from GitHub, on any issue: use the ones in this brief. Never use `gh issue` or `gh project`
- {model}
- Before you commit, run `python3 {measure}` and clean what it \
prints once; it refuses nothing
- Prove a changed message, document or removal with a command's real output
- For a rewrite story, first read the area's history (`git log --stat -- FILES`), list what each \
commit added in code and tests, then write each behavior once as one design
- Keep text a model loads short, and put no personal value or machine path in anything meant to be shared
{check}{layers}- Report the branch, the commits, and anything you skipped or did not check, with its risk
- Start no session. When you need a decision, choose the option you recommend and write the reason in the commit message"""
LAYER_RULE = "- This repo has docs/LAYERS.json: a new module goes in a layer there, and before you commit run `python3 scripts/lib/layer_check.py .` and fix what it prints\n"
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


def headless_brief(n: int, story: dict, extras: str = "", note: str = "", repo=None) -> str:
    """The one brief a headless builder gets, for the drain (#877): the story, what it names, and rules that end at the commit.
    `extras` is text between the story and the rules (code excerpts, owner decisions) and `note` says why an earlier builder stopped.
    `repo` is the worktree the builder works in; a repo with docs/LAYERS.json gets the layer rule (#3078)."""
    builder, reader, why = intake.models(story, f"story-{n}")  # the same names the runner starts (#1015), and the rule that chose the builder (#1026)
    review = agent_loop.review_mode(intake.size_of(story), story.get("labels") or (), intake.files_area(story.get("body") or ""), intake.priority_of(story),
                                    intake.is_rewrite(story.get("body")))
    read = review == "full"
    review_note = (f"a fresh {reader.capitalize()} reader reads the commit before it lands" if read
                   else "repository validation and commit gates check the commit before it lands")
    model = f"Run on {builder.capitalize()} ({why}), and {review_note}"
    body = (story.get("body") or "").strip()
    layers = LAYER_RULE if repo and (Path(repo) / "docs" / "LAYERS.json").is_file() else ""
    rules = HEADLESS_RULES.format(measure=MEASURE, n=n, model=model, check=check_rule(body), layers=layers)
    added = extras + chr(10) if extras else ""
    text = f"Story #{n}: {story['title']}\n\n{body}\n\n{added}{rules}\n"
    if note:
        text += f"\nAn earlier builder stopped here: {note}\nContinue from the work already in this worktree.\n"
    return text


EXCERPT_CHARS = 6000  # the most code a brief carries (#887)
CALLERS_PER_FUNCTION = 4
MAP_ROWS = 12  # the most docs/SYSTEM-MAP.md rows a brief carries (#2450)
TESTS_PER_FUNCTION = 4


def _referencing_tests(repo: Path, name: str) -> list[tuple[str, str]]:
    """Up to TESTS_PER_FUNCTION (file, test_function) tuples where test files reference the name."""
    try:
        # Find all files referencing the name
        ran = subprocess.run(["git", "-C", str(repo), "grep", "-l", re.escape(name)], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    all_files = ran.stdout.splitlines()
    # Filter for test files
    test_files = [f for f in all_files if f.startswith(("test_", "tests/")) or f.endswith("_test.py") or "/test_" in f or "tests/" in f]
    found = []
    for test_file in test_files:
        try:
            text = (repo / test_file).read_text(encoding="utf-8")
            tree = ast.parse(text)
        except (OSError, SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                # Check if this test function references the name
                source = "\n".join(text.splitlines()[node.lineno - 1:node.end_lineno])
                if re.search(rf"\b{re.escape(name)}\b", source):
                    found.append((test_file, node.name))
                    if len(found) >= TESTS_PER_FUNCTION:
                        return found
    return found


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
    module = Path(skip).stem
    try:
        ran = subprocess.run(["git", "-C", str(repo), "grep", "-n", "-E", rf"(^|[^A-Za-z0-9_]){name}\(", "--", "*.py"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    found = []
    for line in ran.stdout.splitlines():
        if re.search(rf"def {re.escape(name)}\b", line) or line.startswith(skip + ":"):
            continue
        # a hit on another object's method (json.load for load) is dropped; module.name stays when that module is the one defining it
        parts = line.split(":", 2)
        if len(parts) >= 3 and (dotted := re.findall(rf"([A-Za-z0-9_.]*)\.{re.escape(name)}\(", parts[2])) \
                and not any(owner.rsplit(".", 1)[-1] == module for owner in dotted):
            continue
        found.append(line)
    return found[:CALLERS_PER_FUNCTION]


def map_rows(body: str, repo) -> list[str]:
    """The docs/SYSTEM-MAP.md rows that name a Files area path or its folder, at most MAP_ROWS: a job's row names its places, an older
    map's row its folder. [] when the repo has no map."""
    try:
        text = (Path(repo) / "docs" / "SYSTEM-MAP.md").read_text(encoding="utf-8")
    except OSError:
        return []
    area = [p for p in intake.files_area(body) if intake.PATH_LIKE.search(p)]
    named = intake.folders(area, repo)
    folders = [p.rstrip("/") if p in named else Path(p).parent.as_posix() for p in area]
    rows = [line for line in text.splitlines() if line.startswith("| ")]
    found = [line for folder in folders for line in rows if line.split("|")[1].strip() == folder]
    found += [line for path in area for line in rows if path in re.split(r"[|,\s`]+", line)]
    return list(dict.fromkeys(found))[:MAP_ROWS]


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
    """The brief's repo facts: named code and map rows, or ''."""
    repo, parts, total, out = Path(repo), [], 0, ""
    for rel in intake.files_area(body):
        if not rel.endswith(repo_checks.STYLE_SUFFIXES):
            continue
        text = (repo / rel).read_text("utf-8", "replace") if (repo / rel).is_file() else ""
        for name, source in _functions(repo / rel, body):
            if total >= EXCERPT_CHARS:  # the budget is full, so no further grep for callers or tests
                continue
            callers = _callers(repo, name, rel)
            tests = _referencing_tests(repo, name) if total + len(callers) * 20 <= EXCERPT_CHARS else []
            called = "\nCallers:\n" + "\n".join(f"  {c}" for c in callers) if callers else ""
            test_lines = []
            left_out = 0
            for test_file, test_func in tests:
                test_line = f"{test_file}: {test_func}"
                if len("\n".join(test_lines + [test_line])) <= 200:  # reasonable space for tests section
                    test_lines.append(test_line)
                else:
                    left_out += 1
            tested = ""
            if test_lines:
                tested = "\nTests:\n" + "\n".join(f"  {t}" for t in test_lines)
                if left_out > 0:
                    tested += f"\n  ({left_out} more tests reference this function)"
            part = f"{rel}: {name}\n```python\n{source}\n```" + called + tested
            if total + len(part) <= EXCERPT_CHARS:  # a part too large for what is left is skipped alone, and the smaller ones after it still appear
                parts.append(part)
                total += len(part)
    out = "".join(part + "\n\n" for part in parts)
    rows = map_rows(body, repo)
    sections = []
    if out:
        sections.append(f"Code the story names:\n\n{out}")
    if rows:
        sections.append("The docs/SYSTEM-MAP.md rows for the paths the story names:\n" + "\n".join(rows) + "\n")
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
    key, limit = f"{slug}#{n}", log_action.CLAIM_HOURS * 3600
    with failure_log.locked(gh_budget.claims_path()):
        claims = gh_budget.read_claims()
    mine = claims.get(key) or {}
    return f"held by {mine.get('agent')}" if mine and now - float(mine.get("at", 0)) < limit else ""


def write_claim(slug: str, n: int, now: float, agent: str, owed: bool = False) -> None:
    """Record a claim for that agent. `owed` marks that release comment is still pending."""
    path = gh_budget.claims_path()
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
    path = gh_budget.claims_path()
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
