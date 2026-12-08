"""Launcher command `land`: `olivercode land WORKTREE STORY` puts a story's commit on origin/main.

It squashes a branch of several commits into one whose message is the first commit's title and the story number, adds that number to a lone commit that names no story, rebases that on origin/main, so a merge of main on the branch keeps its resolution, runs the repo's validation up to twice unless a passing run already recorded the same tree, pushes the landing branch and retries up to four times when main moves. After a push it fast-forwards the main
checkout when that is clean and prints how far behind an edited or diverged one is. The log is ~/.olivercode/land/land-REPO-N.log (under OLIVERCODE_HOME when set) and ends
with `RESULT pushed SHA`, `RESULT rebase-conflict`, `RESULT validate-failed`, `RESULT squash-failed` (the commits could not be squashed), `RESULT dirty-worktree` (uncommitted files), `RESULT no-validate` (no validation command), `RESULT cut-grew` (a Deletes story whose commits add more lines than they remove), `RESULT unplanned-file` (an added file no Creates line names, other than the test file of a created module), `RESULT unproven-test` (an added test that passes on the base, unless a `Pins behavior: file::test` line names it), `RESULT push-failed` (the push failed while main stood still) or `RESULT main-kept-moving` (a land keeps retrying with a short pause for ten minutes while main moves and each rebase is clean). A second land for a story that is already running refuses.
A commit that changes a file outside its story's Files area lands and the story gets a comment naming the files; a commit that adds a skip or `|| true` to a test, or removes assertions without removing code, ends with `RESULT weakened-test`, except a signal guard in a stop function, skips rewritten as one name and skips moved with a deleted test file into a new one and an assertion moved into an existing test file the commit edits; a story that cannot be read over REST ends with `RESULT scope-unchecked`.
A story's `Removes tests: file::test` line lets that test go when the commit deletes it whole and the Files area lists its file; the log and a story comment name it. A `Removes assertions: file::test` line lets the first assertion the commit cuts from that test go when the test stays and the Files area lists its file; a second cut, or a file the area omits, refuses.
A pushed story whose body has a section headed `After landing` or `Machine step` gets one open owner-queue line naming the step, and the land prints and logs it, unless the section starts with `Nothing`.

A landed story is cleaned up here: the worktree, the local branch and the remote branch are deleted. Work that did not land
stays in its worktree, and no branch is pushed for it.
`promote` in this module moves the owner's staging branch to main after CI, the upgrade rehearsal and one validation, and refuses before the push on an open P0 story, unread audit files or tracked lines over the size goal.
"""

from __future__ import annotations

import ast
import builtins
import contextlib
import fcntl
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import Counter
from pathlib import Path

from lib import agent_loop, backlog_setup, bug_speed, cmd_owner, failure_log, gh_budget, intake, local_config, maintain, open_issues, repo_gates, repo_state, run_lock, run_scope, usage_sessions, validated
from lib.validate_gates import PROGRESS  # the lines that also print on the terminal while a land validates (#776)
from lib.limits import TEST_FILE
from lib.local_config import OC_ROOT
from lib import gitfiles

TRIES = 4
BUDGET = 600  # seconds a land keeps retrying after TRIES clean rebases while main keeps moving (#784)
PAUSE = 5
USAGE = "Usage: olivercode land WORKTREE STORY [--session SESSION_ID]"
# shortcut: only the name both unittest and pytest collect by default; read the runner's config when a repo moves tests to another one
COLLECTED = re.compile(r"(^|/)test_[^/]*\.py$")
VALIDATION_FILE = re.compile(r"validat|\.githooks/|\.github/workflows/")
SKIP = re.compile(r"@(?:unittest\.|pytest\.mark\.)?skip|\bskip(?:Test|If|Unless)?\(|\.skip\(|\bx(?:it|describe|test)\(|mark\.xfail")
OR_TRUE = re.compile(r"\|\|\s*true\b")
ASSERT = re.compile(r"\bassert\w*\(|\bassert\s|\bexpect\(")
# A stop function of a shell script holds only these statements, and only its guards may swallow a result (#1665)
SHELL_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
SHELL_VAR = rf'"\$(?:{SHELL_NAME}|\{{{SHELL_NAME}\}}|[1-9]|@)"'
SHELL_TARGET = rf'(?:[0-9]+|"\$!"|{SHELL_VAR})'
STOP_OPENER = re.compile(rf"({SHELL_NAME})\(\) \{{(?=[ \t]|$)")
STOP_STATEMENT = re.compile(
    rf"(?:(?P<guard>kill[ \t]+-(?:TERM|KILL|INT|HUP|STOP|CONT|15|9|2|1)(?:[ \t]+{SHELL_TARGET})+(?:[ \t]+(?:2>/dev/null|>/dev/null|2>&1))*[ \t]*\|\|[ \t]*true)"
    rf"|local(?P<local>(?:[ \t]+{SHELL_NAME})+)"
    rf"|for[ \t]+(?P<loop>{SHELL_NAME})[ \t]+in(?:[ \t]+(?:{SHELL_VAR}|\$\(pgrep[ \t]+-P[ \t]+{SHELL_TARGET}[ \t]+2>/dev/null\)))+"
    rf"|(?P<done>done)|sleep[ \t]+[0-9]+|(?P<call>{SHELL_NAME})(?:[ \t]+{SHELL_VAR})*)[ \t]*(?:;|$)")
SHELL_SHEBANG = re.compile(r"#![ \t]*(?:\S*/)?(?:env[ \t]+)?(?:ba|da)?sh(?![\w.-])")
PENDING = "After-landing step pending"  # how the line starts that the drain reads from a land's output (#1566)
# A section is headed by a Markdown heading or a bold line, so a scenario that only says "after landing" is none. The heading stays out of it, and it
# ends at the next heading, bold heading line or story metadata line (#1796).
STEP_HEAD = r"(?:After landing|Machine step)\b"
AFTER_LANDING = re.compile(
    rf"^[ \t]*(?:#{{1,6}}[ \t]*\**{STEP_HEAD}[^\n]*|\*\*{STEP_HEAD}[^\n]*?(?:\*\*|$))(.*?)"
    rf"(?=^[ \t]*(?:#{{1,6}}[ \t]|\*\*{STEP_HEAD}|\*\*[^*\n]+\*\*[ \t:\r]*$)"
    r"|^[ \t*]*(?:Epic|Blocked by|Priority|Size|Work type|Existing coverage checked|Fit|Repeatable|Left out|Files area|Removes tests|Removes assertions|Renames|Creates|Pins behavior|Related):"
    r"|\Z)", re.I | re.M | re.S)


def _run(wt: Path, log, *cmd: str, env: dict | None = None) -> bool:
    try:
        return subprocess.run(cmd, cwd=wt, stdout=log, stderr=log, env=env).returncode == 0
    except OSError as exc:
        log.write(f"{cmd[0]}: {exc}\n")
        return False


class _Stop(Exception):
    """Ends a landing from inside its validation with the result word it carries."""


def _validates(wt: Path, log, after_wait=None) -> bool:
    """Validate up to twice, each run holding a validation turn, in a temp folder of its own and held to the runner's time limit. Every
    line goes to the log, and each gate's start, finish and budget line, and a wait for a turn, also print at that moment. A run that waited calls
    `after_wait` with the seconds, and is not needed when that returns True. Each run that starts adds its validation row to the run log."""
    def waiting(line: str, flush: bool = True) -> None:
        log.write(line + "\n")
        log.flush()
        print(line, flush=flush)

    for _ in range(2):
        with agent_loop.turn(waiting) as (waited, env):
            if waited and after_wait and after_wait(waited):
                return True
            began, output, code = time.monotonic(), [], None
            try:
                with run_scope.popen(agent_loop.validation_command(wt) or ["false"], timeout=agent_loop.VALIDATE_TIMEOUT, env=env, cwd=wt,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace") as proc:
                    for line in proc.stdout:
                        log.write(line)
                        output.append(line)
                        if line.startswith(PROGRESS):
                            print(line.rstrip("\n"), flush=True)
                    code = proc.wait()
                if proc.timed_out:
                    log.write(f"validate: ran past {agent_loop.VALIDATE_TIMEOUT} seconds and was stopped.\n")
            except OSError as exc:
                log.write(f"validate: {exc}\n")
            if code is not None:  # a command that never started has no exit code, so it gets no row
                text = "".join(output)
                tail = agent_loop.gate_tail(text)
                if proc.timed_out:
                    code, tail = agent_loop.TIMED_OUT, f"Validation ran past {agent_loop.VALIDATE_TIMEOUT} seconds and was stopped."
                agent_loop.log_validation(wt, waited, time.monotonic() - began, code, tail, text)
                if code == 0:
                    return True
        log.write("--- validate failed, rerun\n")
        log.flush()
    return False


def touched_tests(wt: Path, base: str) -> list[str]:
    """The tests/test_*.py files a diff from `base` changes, and those that import a changed .py file. Empty when the diff has no .py file.
    shortcut: an import is matched by its module name on an import line, upgrade when a test reaches code through a name it does not import."""
    changed = gitfiles.run(wt, "diff", "--name-only", "--no-renames", base, "HEAD").stdout.split()
    names = {Path(p).stem for p in changed if p.endswith(".py")}
    found = []
    for test in sorted(Path(wt, "tests").glob("test_*.py")):
        rel = f"tests/{test.name}"
        text = test.read_text(encoding="utf-8", errors="replace") if names and rel not in changed else ""
        if rel in changed or any(re.search(rf"^\s*(?:from|import)\b.*\b{re.escape(n)}\b", text, re.M) for n in names):
            found.append(rel)
    return found


def validate_tests(wt: Path, base: str) -> list[str]:
    """The test files validation runs alone for a story, or [] so the full validation runs: when the repo's validation is not scripts/validate.sh,
    or no test is touched. A run of them records no pass, so the landing still runs the full suite once."""
    return touched_tests(wt, base) if agent_loop.validation_command(wt) == ["bash", "scripts/validate.sh"] else []


def link_venv(main: Path, wt: Path) -> bool:
    """Link the main checkout's .venv and node_modules into a new worktree so validation finds the repo's interpreter and
    dependencies. Returns True when it linked either. A repo without a folder, or a worktree that already has one, is left alone."""
    linked = False
    for name in (".venv", "node_modules"):
        source, target = main / name, wt / name
        if not source.is_dir() or target.exists() or target.is_symlink():
            continue
        try:
            target.symlink_to(source, target_is_directory=True)
        except OSError:
            continue
        linked = True
        # a .gitignore that matches directories only (`node_modules/`) misses a symlink, so info/exclude keeps the link out of `git add -A`
        ignored = gitfiles.run(wt, "check-ignore", "-q", name).returncode != 1
        exclude = "" if ignored else gitfiles.run(wt, "rev-parse", "--git-path", "info/exclude").stdout.strip()
        if exclude:
            with contextlib.suppress(OSError):
                (wt / exclude).parent.mkdir(parents=True, exist_ok=True)
                with (wt / exclude).open("a") as f:
                    f.write(f"/{name}\n")
    return linked


def _hooks_folder(main: Path, wt: Path) -> str:
    """The folder the repo's core.hooksPath names, relative to the worktree, when it lies inside the repo and the worktree's branch holds a git
    hook there. Else .githooks.
    shortcut: an untracked hooks folder such as .husky/_ is not copied into a worktree, so .githooks is set, upgrade when a repo generates its hooks."""
    named = Path(gitfiles.run(main, "config", "--type=path", "--get", "core.hooksPath").stdout.strip())
    if named.is_absolute() and named.is_relative_to(main):
        named = named.relative_to(main)
    inside = named.parts and not named.is_absolute() and ".." not in named.parts
    return str(named) if inside and any((wt / named / hook).is_file() for hook in repo_gates.GIT_HOOKS) else ".githooks"


def prepare_worktree(wt: Path, main: Path | None = None) -> list[str]:
    """Make a worktree accept its first commit: hooksPath set for this worktree alone (plain `git config` does not override
    config.worktree) to the folder the repo uses, the hooks built, the virtualenv linked. Returns what failed, each with its words."""
    main, problems = main or _main_checkout(wt), []
    if main and main != wt:
        link_venv(main, wt)
    builder = wt / "scripts" / "build-hooks.py"
    if builder.is_file() and subprocess.run([sys.executable, str(builder)], cwd=wt, capture_output=True).returncode:
        problems.append("scripts/build-hooks.py failed, so the hooks are not built")
    if gitfiles.run(wt, "config", "extensions.worktreeConfig", "true").returncode or gitfiles.run(wt, "config", "--worktree", "core.hooksPath", _hooks_folder(main or wt, wt)).returncode:
        problems.append("git would not set core.hooksPath for this worktree")
    return problems


def add_worktree(repo: Path, wt: Path, n: str, base: str = "") -> list[str]:
    """`olivercode worktree add N`: create story/N from base, then prepare it. Returns what failed, empty when it is ready to commit."""
    base = base or f"origin/{agent_loop.default_branch(repo)}"
    wt.parent.mkdir(parents=True, exist_ok=True)
    made = subprocess.run(["git", "-C", str(repo), "worktree", "add", str(wt), "-b", f"story/{n}", base], capture_output=True, text=True)
    if made.returncode:
        return [f"the worktree was not created: {(made.stderr or made.stdout).strip()}"]
    return prepare_worktree(wt, repo)


PARTIAL = "Partial work from a stopped builder"  # opens the subject of the commit the drain makes to save a stopped builder's work (#1328)
RESUME_NOTE = ("Earlier partial work is present on branch story/{n}. Run `git status` and `git log` first, check what the earlier session already did, "
               "and continue from it without redoing it.")
MERGE_NOTE = "Merge the landing branch in with `git merge {base}`, resolve the conflicts and commit with (#{n}) in the message."


def resume_worktree(repo: Path, wt: Path, n: str, base: str) -> tuple[list[str], str]:
    """Make story/N's worktree for a builder. A fresh story gets a new branch from base. When the branch or worktree already exists
    (an earlier session stopped), the branch is reused: the worktree is attached when missing, commits and uncommitted changes stay, and the
    branch is rebased onto base when that is clean. Returns (problems, note for the builder's brief), the note empty for a fresh story."""
    first = add_worktree(repo, wt, n, base)
    if not first or "already" not in first[0]:
        return first, ""
    branch = f"story/{n}"
    if not (wt / ".git").exists():
        gitfiles.run(repo, "worktree", "prune")
        made = gitfiles.run(repo, "worktree", "add", str(wt), branch)
        if made.returncode:
            return [f"the worktree was not attached to {branch}: {(made.stderr or made.stdout).strip()}"], ""
    problems = prepare_worktree(wt, repo)
    note = RESUME_NOTE.format(n=n)
    if gitfiles.run(wt, "merge-base", "--is-ancestor", base, "HEAD").returncode == 0:
        return problems, note
    if gitfiles.run(wt, "rebase", "--autostash", base).returncode:
        gitfiles.run(wt, "rebase", "--abort")
        note += f" The branch conflicts with {base}, so it was left where it was and not rebased. {MERGE_NOTE.format(base=base, n=n)}"
    else:
        note += f" The branch was rebased onto {base}."
    return problems, note


def _main_checkout(wt: Path) -> Path | None:
    common = gitfiles.run(wt, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    return Path(common).parent if common else None


def squash(wt: Path, story: str, log) -> bool:
    """Replace a branch's commits since it left origin/main, or last merged it, with one commit holding the same tree, so main gains one commit per
    story and a conflict a merge commit resolved stays resolved through the rebase. Its message is the first non-merge commit's subject
    with the story number, passing over saved partial work, so a finished branch never reads as unfinished. A branch of one commit keeps its own message
    when its subject ends in (#N), the form placement's landing_sha reads, and else gains the number and keeps its body. Returns False when the squash failed."""
    upstream = f"origin/{agent_loop.default_branch(wt)}"
    commits = gitfiles.run(wt, "log", "--reverse", "--format=%p%x09%s", f"{upstream}..HEAD").stdout.splitlines()
    alone = len(commits) == 1
    if not commits or alone and commits[0].endswith(f"(#{story})"):
        return True
    subjects = [subject for parents, _, subject in (c.partition("\t") for c in commits) if " " not in parents]  # two parents make a merge
    title = re.sub(r"\s*\(#\d+\)\s*$", "", next((s for s in subjects if not s.startswith(PARTIAL)), "")).strip() or f"Story {story}"
    tree = gitfiles.run(wt, "rev-parse", "HEAD^{tree}").stdout.strip()
    fork = gitfiles.run(wt, "merge-base", upstream, "HEAD").stdout.strip()
    body = gitfiles.run(wt, "log", "-1", "--format=%b").stdout.strip() if alone else ""
    made = gitfiles.run(wt, "commit-tree", tree, "-p", fork, "-m", f"{title} (#{story})", *(["-m", body] if body else []))
    new = made.stdout.strip()
    if made.returncode or not new or gitfiles.run(wt, "reset", "--soft", new).returncode:
        log.write(f"--- squash failed: {made.stderr.strip()}\n")
        return False
    log.write(f"--- squashed {len(commits)} commits into {new[:8]}\n")
    return True


def refusal(wt: Path) -> tuple[str, str]:
    """(result word, message) when wt must not land: it holds uncommitted files, which the push would leave behind, or it has no validation command,
    which no run can pass. ("", "") when it may land."""
    dirty = [line[3:] for line in gitfiles.run(wt, "status", "--porcelain").stdout.splitlines() if line.strip()]
    if dirty:
        return "dirty-worktree", f"Refused: {wt} has uncommitted files, so nothing landed: {', '.join(dirty[:10])}. Commit them by explicit path or remove them."
    if agent_loop.validation_command(wt) is None:
        return "no-validate", f"Refused: {wt} has no validation command, so nothing can check the commit and it is not read as done. Fix: {agent_loop.NO_VALIDATION_FIX}"
    return "", ""


def _story_slug(wt: Path) -> str:
    """owner/name of the repo the story lives in: the origin remote names it, so a fork's inherited config does not. "" when none is found."""
    main = _main_checkout(wt) or wt
    try:
        origin = backlog_setup.origin_owner_name(main)
        if origin:
            return f"{origin[0]}/{origin[1]}"
        cfg = local_config.backlog_config(main)
        return f"{cfg['repoOwner']}/{cfg['repoName']}"
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def _gh(*args: str) -> str | None:
    """The output of one `gh api` REST call, which spends no GraphQL points. None when it fails. A write is recorded, never refused."""
    try:
        done = intake.gh_api(list(args))
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None


def story_body(wt: Path, story: str) -> str | None:
    """The story's body, or None when it cannot be read."""
    slug = _story_slug(wt)
    return _gh(f"repos/{slug}/issues/{story}", "--jq", '.body // ""') if slug else None


def _story_comment(wt: Path, story: str, text: str, told: set[str], log) -> None:
    """Post text on the story unless this land already did, as `told` records, so a retry repeats no comment. A failed post changes nothing about
    the landing, whose log already says it. Where OliverCode may write nothing (log_action.write_refusal), the log and the terminal say
    why once and the landing goes on."""
    if text not in told and (slug := _story_slug(wt)):
        told.add(text)
        from log_action import write_refusal  # noqa: PLC0415 -- backlog_setup puts the backlog scripts on the path
        if why := write_refusal(slug, _main_checkout(wt) or wt, intake.gh_api):
            line = f"No comment is posted on story #{story}: {why}."
            if line not in told:
                told.add(line)
                log.write(line + "\n")
                print(line, flush=True)
            return
        _gh(f"repos/{slug}/issues/{story}/comments", "-f", f"body={text}")


def pending_step(wt: Path, story: str, body: str, log) -> None:
    """For a body with an after-landing section, queue one open owner line naming the story and the step, and say it in the log and on the terminal.
    A section whose text starts with "Nothing" has no step. Its key is its own, so it never holds back the story's stop line. The push is done, so a queue that cannot be written fails nothing."""
    found = [text for text in AFTER_LANDING.findall(body) if not re.match(r"[\W_]*Nothing\b", text, re.I)]
    if not found:
        return
    step = " ".join(" ".join(found).split()).strip(" :*")[:300] or "read it in the story"
    key = f"after-landing:{_story_slug(wt)}#{story}"
    line = f"{PENDING} for story #{story}: {step}"
    try:
        try:
            cmd_owner.add("land", line, key=key)
        except ValueError:  # the queue refuses text that reads as a secret, so the line points at the story instead
            line = f"{PENDING} for story #{story}: read it in the story"
            cmd_owner.add("land", line, key=key)
    except OSError as exc:
        line += f" (no owner line was written: {exc})"
    log.write(line + "\n")
    print(line, flush=True)


def _changed_lines(diff: str) -> list[tuple[str, int, str, str, int]]:
    """(path, line, sign, text, was) for each changed line of a zero-context diff. The line is its number in the file after the commit, so a
    removed line names the spot it left. `was` is a removed line's number in the file before the commit, and 0 for an added one."""
    rows, old, path, new, was, header = [], "", "", 0, 0, False
    for raw in diff.splitlines():
        if raw.startswith("diff --git "):
            header = True
        elif header and raw.startswith("--- "):
            old = raw[6:] if raw.startswith("--- a/") else ""
        elif header and raw.startswith("+++ "):
            path = raw[6:] if raw.startswith("+++ b/") else old
        elif raw.startswith("@@"):
            header, new = False, max(1, int(re.search(r"\+(\d+)", raw).group(1)))  # git writes +0 for a removal before line 1
            was = int(re.search(r"-(\d+)", raw).group(1))
        elif raw.startswith("+"):
            rows.append((path, new, "+", raw[1:], 0))
            new += 1
        elif raw.startswith("-"):
            rows.append((path, new, "-", raw[1:], was))
            was += 1
    return rows


def _test_functions(source: str) -> dict[str, tuple[int, int]] | None:
    """{`name` or `Class::name`: (first line, last line)} of each function in a Python file, decorators included. None when it does not parse."""
    try:
        todo = [("", ast.parse(source))]
    except (SyntaxError, ValueError):
        return None
    found = {}
    while todo:
        prefix, node = todo.pop()
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found[prefix + child.name] = (min(n.lineno for n in [child, *child.decorator_list]), child.end_lineno)
            else:
                todo.append((f"{prefix}{child.name}::" if isinstance(child, ast.ClassDef) else prefix, child))
    return found


def _answering(name: str, old: dict, new: dict) -> tuple[list[str], list[str]]:
    return tuple([q for q in found if q == name or q.endswith(f"::{name}")] for found in (old, new))


def _removed_whole(wt: Path, since: str, declared: list[str]) -> tuple[list[str], dict[str, set[int]]]:
    """(the declared tests this commit deletes whole, {file: the base line numbers of the assertions in them}). A test is deleted whole
    when exactly one function on the base answers to its name, none in the commit does and the commit adds none of its bare name, so a test that
    stays, moves to another class or shares its name excuses nothing; `Class::name` tells two of one name apart.
    shortcut: only Python files parse, so a declared test in another language is still refused; upgrade when a story has to remove one."""
    gone, excused = [], {}
    for entry in declared:
        path, _, name = entry.partition("::")
        before = gitfiles.run(wt, "show", f"{since}:{path}").stdout
        old, new = _test_functions(before), _test_functions(gitfiles.run(wt, "show", f"HEAD:{path}").stdout)  # a deleted file reads as empty
        if old is None or new is None:
            continue
        was, left = _answering(name, old, new)
        if len(was) != 1 or left or any(q.split("::")[-1] == was[0].split("::")[-1] for q in new.keys() - old.keys()):
            continue
        first, last = old[was[0]]
        lines = before.split("\n")
        gone.append(entry)
        excused.setdefault(path, set()).update(n for n in range(first, last + 1) if ASSERT.search(lines[n - 1]))
    for path in excused:  # a file deleted whole with every test named takes its helpers' assertions too (#1956)
        old = _test_functions(gitfiles.run(wt, "show", f"{since}:{path}").stdout)
        named = {e.partition("::")[2] for e in gone if e.startswith(f"{path}::")}
        if not gitfiles.run(wt, "show", f"HEAD:{path}").stdout and all(any(q == n or q.endswith(f"::{n}") for n in named) for q in old or () if q.split("::")[-1].startswith("test")):
            lines = gitfiles.run(wt, "show", f"{since}:{path}").stdout.split("\n")
            excused[path] = {n for n, text in enumerate(lines, 1) if ASSERT.search(text)}
    return gone, excused


def _cut_assertions(wt: Path, since: str, declared: list[str], rows: list[tuple[str, int, str, str, int]]) -> dict[str, set[int]]:
    """{file: the base line of the assertion each `Removes assertions: file::test` entry lets go}. An entry excuses the first assertion
    the diff removes from that test whose statement it does not add back, else the first it removes, so a split test's moved lines leave
    the dropped one excused (#2425), only when one function answers to its name on the base and still does at HEAD; a second removal is refused.
    shortcut: Python files only, one assertion per entry; upgrade when a story must cut several from one test, by naming the entry twice."""
    excused = {}
    for entry in declared:
        path, _, name = entry.partition("::")
        old, new = (_test_functions(gitfiles.run(wt, "show", f"{rev}:{path}").stdout) for rev in (since, "HEAD"))
        if old is None or new is None:
            continue
        was, left = _answering(name, old, new)
        if len(was) != 1 or len(left) != 1:
            continue
        first, last = old[was[0]]
        taken = excused.setdefault(path, set())
        back = {text.strip() for _, _, sign, text, _ in rows if sign == "+"}
        cuts = [(text.strip() in back, n) for p, _, sign, text, n in rows if p == path and sign == "-" and first <= n <= last and ASSERT.search(text) and n not in taken]
        cut = min(cuts, key=lambda cut: cut[0], default=(False, None))[1]
        if cut:
            taken.add(cut)
    return excused


def _asserting(sources: dict[str, str]) -> list[tuple[str, tuple[str, str], list[int]]]:
    """(path, key, assertion line numbers) of each statement holding an assertion in the Python sources that parse. A line belongs to the innermost
    statement around it. The key is the statement's whole lines without their indentation, and its syntax tree, so indentation inside a string
    still counts."""
    found = []
    for path, source in sources.items():
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            continue
        lines, owner, held = source.split("\n"), {}, {}
        for node in ast.walk(tree):  # breadth first, so an inner statement takes its lines from the one around it
            if isinstance(node, ast.stmt):
                owner.update(dict.fromkeys(range(node.lineno, node.end_lineno + 1), node))
        for number, node in sorted(owner.items()):
            if ASSERT.search(lines[number - 1]):
                held.setdefault(node, []).append(number)
        for node, numbers in held.items():
            text = "\n".join(line.strip() for line in lines[node.lineno - 1:node.end_lineno])
            found.append((path, (text, ast.dump(node)), numbers))
    return found


def _renamed(old: tuple[str, str], new: tuple[str, str], was: set[str], made: set[str]) -> bool:
    """Whether statement key `new` is `old` with nothing changed but words in `was` that became words in `made`. Empty sets mean equal keys."""
    for a, b in zip(old, new):
        if a != b:
            x, y = re.split(r"(\w+)", a), re.split(r"(\w+)", b)
            if len(x) != len(y) or any(p != q and not (p in was and q in made) for p, q in zip(x, y)):
                return False
    return True


def _parsed(source: str) -> ast.Module | None:
    """The tree of a Python source that parses and holds no star import, else None."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    return None if any(isinstance(node, ast.alias) and node.name == "*" for node in ast.walk(tree)) else tree


def _bindings(tree: ast.Module, word: str) -> list[ast.AST]:
    """Each node of the tree that binds, deletes or declares `word`."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            bound = [] if isinstance(node.ctx, ast.Load) else [node.id]
        elif isinstance(node, ast.alias):
            bound = [node.asname or node.name.split(".")[0]]
        elif isinstance(node, ast.keyword):  # a call's keyword argument binds nothing here
            continue
        else:
            bound = [getattr(node, field, None) for field in ("name", "arg", "rest")] + list(getattr(node, "names", []))
        if word in bound:
            found.append(node)
    return found


def _imported(tree: ast.Module, word: str) -> str | None:
    """The module `word` names, when each of its bindings is a top-level `import module as word`, alias optional. Else None."""
    top = {id(alias): alias.name for stmt in tree.body if isinstance(stmt, ast.Import)
           for alias in stmt.names if alias.asname or "." not in alias.name}
    modules = {top.get(id(node)) for node in _bindings(tree, word)}
    return modules.pop() if len(modules) == 1 else None


def _decorated(tree: ast.Module) -> dict[int, str]:
    """{line: qualified name} of the decorators of each class or function that shares its qualified name with no other."""
    names, lines, todo = Counter(), {}, [("", tree)]
    while todo:
        prefix, node = todo.pop()
        for child in ast.iter_child_nodes(node):
            inner = prefix
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = f"{prefix}{child.name}::"
                names[inner] += 1
                lines.update({decorator.lineno: inner for decorator in child.decorator_list})
            todo.append((inner, child))
    return {line: name for line, name in lines.items() if names[name] == 1}


def _swapped(old: str, new: str) -> tuple[str, str, str] | None:
    """(a, b, name) when each line is a whole one-line decorator and `new` is `old` with one `a.name` outside every string become `b.name`."""
    x, y = re.split(r"(\w+)", old), re.split(r"(\w+)", new)
    changed = [i for i, (p, q) in enumerate(zip(x, y)) if p != q]
    if len(x) != len(y) or len(changed) != 1 or not old.lstrip().startswith("@"):
        return None
    i = changed[0]
    column = len("".join(x[:i]).lstrip().encode())  # ast counts columns in bytes
    names = []
    for line, word in ((old, x[i]), (new, y[i])):
        try:
            tree = ast.parse(f"{line.strip()}\ndef _(): pass")  # a decorator that runs on to another line does not parse
        except (SyntaxError, ValueError):
            return None
        quoted = {id(inner) for node in ast.walk(tree) if type(node).__name__ in ("JoinedStr", "TemplateStr") for inner in ast.walk(node)}
        names.append([node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                      and (node.value.id, node.value.lineno, node.value.col_offset) == (word, 1, column) and id(node) not in quoted])
    return (x[i], y[i], names[0][0]) if names[0] and names[0] == names[1] else None


def _module_files(paths: list[str], module: str) -> list[str]:
    """The paths that are module `module`: its file or its package, under any folder."""
    stem = "/" + module.replace(".", "/")
    return [path for path in paths if f"/{path}".endswith((f"{stem}.py", f"{stem}/__init__.py"))]


def _follows_re_export(wt: Path, since: str, path: str, gone: tuple[int, str], came: tuple[int, str]) -> bool:
    """Whether skip decorator `came` (line, text) is `gone` calling `name` from the module the old one only re-exported it from."""
    swap = _swapped(gone[1], came[1])
    if not swap:
        return False
    *words, name = swap
    sides = []
    for rev, (number, text), word in zip((since, "HEAD"), (gone, came), words):
        source = gitfiles.run(wt, "show", f"{rev}:{path}").stdout
        tree = _parsed(source)
        if tree is None or source.split("\n")[number - 1:number] != [text]:
            return False
        sides.append((_decorated(tree).get(number), _imported(tree, word)))
    (was, a), (now, b) = sides
    if not (was and was == now and a and b):
        return False
    base, head = (gitfiles.run(wt, "ls-tree", "-r", "-z", "--name-only", rev).stdout.split("\0") for rev in (since, "HEAD"))
    exporters, defining = _module_files(base, a), _module_files(base, b)
    if len(exporters) != 1 or len(defining) != 1 or defining != _module_files(head, b):
        return False
    tree = _parsed(gitfiles.run(wt, "show", f"{since}:{exporters[0]}").stdout)
    if tree is None:
        return False
    exports = {id(alias) for stmt in tree.body if isinstance(stmt, ast.ImportFrom) and not stmt.level and stmt.module == b
               for alias in stmt.names if alias.name == name and alias.asname in (None, name)}
    bound = _bindings(tree, name)
    return bool(bound) and all(id(node) in exports for node in bound)


def _followed_skips(wt: Path, since: str, rows: list[tuple[str, int, str, str, int]]) -> set[tuple[str, int]]:
    """(path, line) of each added skip decorator in a Python test file that only follows a removed re-export. It takes the place of a removed
    line of its own hunk, and a removed line pays for one added line."""
    added = {(path, line) for path, line, sign, _, _ in rows if sign == "+"}
    spare = [row for row in rows if row[2] == "-" and SKIP.search(row[3])]
    followed = set()
    for path, line, sign, text, _ in rows:
        if sign != "+" or not (path.endswith(".py") and TEST_FILE.search(path) and SKIP.search(text)):
            continue
        start = line  # a zero-context hunk's added lines are consecutive, and its removed rows name the first of them
        while (path, start - 1) in added:
            start -= 1
        paid = next((row for row in spare if row[:2] == (path, start) and _follows_re_export(wt, since, path, (row[4], row[3]), (line, text))), None)
        if paid:
            spare.remove(paid)
            followed.add((path, line))
    return followed


def _moved_skips(rows: list[tuple[str, int, str, str, int]], changed: list[list[str]]) -> set[tuple[str, int]]:
    """(path, line) of each added skip in a new test file that a deleted test file held: each deleted copy of the line pays for one."""
    status = {path: letter for letter, path in changed}
    spare = Counter(text.strip() for path, _, sign, text, _ in rows
                    if sign == "-" and status.get(path) == "D" and TEST_FILE.search(path) and SKIP.search(text))
    moved = set()
    for path, line, sign, text, _ in rows:
        if sign == "+" and status.get(path) == "A" and COLLECTED.search(path) and spare[text.strip()]:
            spare[text.strip()] -= 1
            moved.add((path, line))
    return moved


def _outside_names(call: ast.expr) -> set[str]:
    """The names an expression reads that no lambda or comprehension inside it binds."""
    inner = set()
    for node in ast.walk(call):
        if isinstance(node, ast.Lambda):
            bound, parts = {arg.arg for arg in ast.walk(node.args) if isinstance(arg, ast.arg)}, [node.body]
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            bound = {name.id for loop in node.generators for name in ast.walk(loop.target) if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store)}
            parts = [part for part in ast.iter_child_nodes(node) if not isinstance(part, ast.comprehension)]
            for i, loop in enumerate(node.generators):
                parts += [loop.target, *loop.ifs, *([loop.iter] if i else [])]  # the first iterable is read outside
        else:
            continue
        inner |= {id(name) for part in parts for name in ast.walk(part) if isinstance(name, ast.Name) and name.id in bound}
    return {node.id for node in ast.walk(call) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and id(node) not in inner}


def _shares_skip(path: str, line: int, before: str, after: dict[str, str], removed: set[int]) -> bool:
    """Whether added line `line` of test file `path` only names a skip that two or more removed decorators held, and each use of the name takes the
    place of one of them. `after` holds the commit's Python files and `removed` the numbers of the lines it takes out of `path`."""
    tree, old = _parsed(after[path]), _parsed(before)
    assign = next((node for node in tree.body if node.lineno == line), None) if tree and old else None
    if not (isinstance(assign, ast.Assign) and len(assign.targets) == 1 and isinstance(assign.targets[0], ast.Name)):
        return False
    name, call, lines = assign.targets[0].id, assign.value, after[path].split("\n")
    if assign.col_offset or assign.end_lineno != line or lines[line - 1].encode()[assign.end_col_offset:].strip():
        return False
    if not (isinstance(call, ast.Call) and ast.unparse(call.func) == "unittest.skipUnless") or any(isinstance(n, ast.NamedExpr) for n in ast.walk(call)):
        return False
    if hasattr(builtins, name) or name in ("pytestmark", "load_tests") or name.startswith(("test", "setUp", "tearDown")) or name[:2] == name[-2:] == "__":
        return False
    word = re.compile(rf"\b{name}\b")
    if word.search(unicodedata.normalize("NFKC", before)):  # Python reads an identifier in this form
        return False
    imports = {id(alias) for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom)) and node.end_lineno < line for alias in node.names}
    for read in _outside_names(call):
        bound = _bindings(tree, read)
        if not (len(bound) == 1 and id(bound[0]) in imports if bound else hasattr(builtins, read)):
            return False
    uses = []
    for other, source in after.items():
        for number, text in enumerate(unicodedata.normalize("NFKC", source).split("\n"), 1):
            if word.search(text) and (other, number) != (path, line):
                if other != path or lines[number - 1].strip() != f"@{name}":
                    return False
                uses.append(number)
    if len(uses) < 2 or min(uses) < line:
        return False
    decorators = {d.lineno: d for node in ast.walk(old) for d in getattr(node, "decorator_list", [])}
    held = before.split("\n")
    spare = Counter(owner for number, owner in _decorated(old).items()
                    if number in removed and decorators[number].end_lineno == number and held[number - 1].lstrip().startswith("@")
                    and ast.dump(decorators[number]) == ast.dump(call))
    owners = _decorated(tree)
    taken = Counter(owners.get(number) for number in uses)  # None, a line that decorates nothing or a name two share, is never spare
    if taken - spare:
        return False
    span = [(min(n.lineno for n in [node, *getattr(node, "decorator_list", [])]), node) for node in tree.body]
    span = [(start, node) for start, node in span if line < start <= max(uses)]
    return span[0][0] == line + 1 and all(isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) for _, node in span)


def _shared_skips(wt: Path, since: str, rows: list[tuple[str, int, str, str, int]], changed: list[list[str]]) -> set[tuple[str, int]]:
    """(path, line) of each added line in a Python test file that only gives repeated skips one name."""
    asked = [(path, line) for path, line, sign, text, _ in rows
             if sign == "+" and path.endswith(".py") and TEST_FILE.search(path) and SKIP.search(text)]
    if not asked:
        return set()
    after = {p: gitfiles.run(wt, "show", f"HEAD:{p}").stdout for s, p in changed if s != "D" and p.endswith(".py")}
    return {(path, line) for path, line in asked if path in after and _shares_skip(
        path, line, gitfiles.run(wt, "show", f"{since}:{path}").stdout, after, {was for p, _, sign, _, was in rows if p == path and sign == "-"})}


def _definitions(source: str, name: str) -> int:
    """How often the lines of a shell script define a function or an alias called `name`."""
    joined = source.replace("\\\n", "")
    functions = re.findall(rf"(?<![\w-]){name}[ \t]*\([ \t]*\)|(?<![\w-])function[ \t]+{name}(?![\w-])", joined)
    aliases = re.findall(rf"\balias\b.*?(?<![\w-]){name}=", re.sub(r"[\"'\\]", "", joined))
    return len(functions) + len(aliases)


def _stop_body(lines: list[str], first: int, column: int) -> tuple[list[int], set[str]] | None:
    """(the line number of each guard, the names called) of the function whose body starts at `column` of lines[first], when it holds only what a
    stop function may and closes with a brace that only a comment follows. Else None."""
    guards, calls, local, depth, looping = [], set(), set(), 0, False
    for i in range(first, len(lines)):
        if "\\" in lines[i]:
            return None
        rest = lines[i][column if i == first else 0:].lstrip(" \t")
        if i > first and rest.startswith("#"):
            continue
        while rest:
            if looping:  # a for loop's `do` comes next
                do = re.match(r"do(?:[ \t]+|$)", rest)
                if not do:
                    return None
                looping, depth, rest = False, depth + 1, rest[do.end():]
                continue
            if rest.startswith("}"):
                return (guards, calls) if not depth and re.fullmatch(r"\}(?:[ \t]+#.*|[ \t]*)", rest) else None
            found = STOP_STATEMENT.match(rest)
            if not found:
                return None
            if found["guard"]:
                guards.append(i + 1)
            elif found["local"]:
                local.update(found["local"].split())
            elif found["loop"]:
                if found["loop"] not in local:
                    return None
                looping = True
            elif found["done"]:
                depth -= 1
                if depth < 0:
                    return None
            elif found["call"]:
                calls.add(found["call"])
            rest = rest[found.end():].lstrip(" \t")
    return None


def _stop_guards(path: str, source: str) -> set[int]:
    """The numbers of the lines of a shell validation script on which each `|| true` ends a guard in a stop function.
    shortcut: a definition from a sourced file, eval or PATH is not seen, nor an opener inside an earlier open quote or heredoc; parse the shell when
    one hides a result."""
    shell = SHELL_SHEBANG.match(source) if source.startswith("#!") else path.endswith((".sh", ".bash"))
    if not shell or TEST_FILE.search(path) or "workflows/" in path or re.search("[\r\0\x0b\x0c\x1c-\x1e\x85\u2028\u2029]", source):
        return set()
    if any(_definitions(source, name) for name in ("kill", "pgrep", "sleep", "true", "local")):
        return set()
    lines, functions = source.split("\n"), {}
    for i, line in enumerate(lines):
        opener = STOP_OPENER.match(line)
        if not opener or _definitions(source, opener[1]) != 1:
            continue
        # the line may join the one before. A stop function's own lines hold no # and end in no operator, so only its opener needs this check
        above = next((text.rstrip() for text in reversed(lines[:i]) if text.strip() and not text.lstrip().startswith("#")), "")
        body = None if "#" in above or above.endswith(("\\", "|", "|&", "&&")) else _stop_body(lines, i, opener.end())
        if body:
            functions[opener[1]] = body
    while lost := [name for name, (_, calls) in functions.items() if calls - functions.keys()]:
        for name in lost:
            del functions[name]
    guards = Counter(number for numbers, _ in functions.values() for number in numbers)
    return {number for number, count in guards.items() if count == len(OR_TRUE.findall(lines[number - 1]))}


def _guards(wt: Path, since: str, rows: list[tuple[str, int, str, str, int]], changed: list[list[str]]) -> tuple[set[tuple[str, int]], list[str]]:
    """((path, line) of each guard line the changed validation scripts hold after the commit, the refusal of each kept line that was a guard before
    it and is none now)."""
    guarded, found = set(), []
    for _, path in changed:
        if not VALIDATION_FILE.search(path):
            continue
        before, after = (gitfiles.run(wt, "show", f"{rev}:{path}", text=False).stdout.decode(errors="replace") for rev in (since, "HEAD"))
        was, now = _stop_guards(path, before), _stop_guards(path, after)
        gone = {number for p, _, sign, _, number in rows if p == path and sign == "-"}
        came = {number for p, number, sign, _, _ in rows if p == path and sign == "+"}
        # the lines the diff keeps pair up in order
        kept = zip(*([n for n in range(1, source.count("\n") + 2) if n not in changes] for source, changes in ((before, gone), (after, came))))
        found += [f"{path}:{new} keeps || true where it no longer ends a stop function's guard" for old, new in kept if old in was and new not in now]
        guarded |= {(path, number) for number in now}
    return guarded, found


def _entries(path: str, olds: list[int], before: dict[str, str] | None, after: dict[str, str] | None, area: list[str]) -> str:
    """The story lines that excuse the tests holding the base lines `olds` of `path`, each with the count of assertions it cuts, in the form the gate reads,
    and the Files area line when the area omits `path`, or "" when the file does not parse.
    A test gone from the file is a `Removes tests` entry and one that stays is `Removes assertions`; a renamed test excuses nothing."""
    old, new = _test_functions((before or {}).get(path, "")), _test_functions((after or {}).get(path, ""))
    if old is None or new is None:
        return ""
    names = Counter(min((q for q, (a, b) in old.items() if a <= n <= b), key=lambda q: old[q][1] - old[q][0], default="") for n in olds)
    entries = [f"`Removes {'assertions' if q in new else 'tests'}: {path}::{q}` ({names[q]} assertion(s))" for q in sorted(names) if q]
    note = f"; add {path} to the Files area" if path not in area else ""
    return f"; add to the story: {', '.join(entries)} (a renamed test excuses nothing){note}" if entries else ""


def weakened(rows: list[tuple[str, int, str, str, int]], excused: dict[str, set[int]] | None = None,
             before: dict[str, str] | None = None, added: dict[str, str] | None = None, after: dict[str, str] | None = None,
             modules: tuple[set[str], set[str]] = (frozenset(), frozenset()), followed: set[tuple[str, int]] = frozenset(),
             guarded: set[tuple[str, int]] = frozenset(), area: list[str] = ()) -> list[str]:
    """What in a commit weakens a test, each as `file:line reason`: a skip added to a test file, `|| true` added to a test or validation
    file, or assertions removed from a test file net of the ones added to it. Assertions may go when the commit deletes more non-blank code
    outside the tests than it adds there, since that is the code they covered. A one-line edit nets to zero, so it covers nothing.
    `excused` holds the assertion lines of the declared tests the commit deletes whole. Only those the diff removes are left out of the count, and an
    added assertion with the text of one is that line moved, so it makes up for no other removal.
    `before` and `after` hold the sources of the Python test files the commit deletes or edits, as they were and as the edited ones are now, and
    `added` those of the new ones the test runner collects. A removed statement that appears whole in a new one, or added to an edited one, has moved: each new statement
    covers one removal and offsets nothing else. `modules` names the base's modules and the ones the commit creates, and a statement
    still matches when only such a base name became such a new one. `followed` holds the (file, line) of each added skip that
    only follows a removed re-export, names repeated skips once or moved with its file, and `guarded` that of each line whose every `|| true` ends a guard in a
    stop function. Neither is counted."""
    found, lost, excused = [], {}, excused or {}
    moved = Counter(text.strip() for path, _, sign, text, was in rows if sign == "-" and ASSERT.search(text) and was in excused.get(path, ()))
    code = [sign for path, _, sign, text, _ in rows if not TEST_FILE.search(path) and text.strip()]
    net_code = code.count("-") - code.count("+")
    counted = set()  # (sign, path, line) of the assertion lines left out of the count; a removed line goes by its number before the commit
    for path, line, sign, text, _ in rows:
        if sign == "+" and TEST_FILE.search(path) and ASSERT.search(text) and moved[text.strip()]:
            moved[text.strip()] -= 1
            counted.add(("+", path, line))
    new = [(path, key, numbers) for path, key, numbers in _asserting(added or {})
           if not any(("+", path, n) in counted for n in numbers)]  # the copy of a declared removal covers nothing else
    put = {(path, line) for path, line, sign, _, _ in rows if sign == "+"}  # a statement of an edited test file whose assertion lines the diff adds is a copy too (#1951)
    new += [(path, key, numbers) for path, key, numbers in _asserting(after or {})
            if all((path, n) in put and ("+", path, n) not in counted for n in numbers)]
    held = _asserting(before or {})
    # a statement has left its file when the file holds it fewer times than before and the diff removes its assertion lines
    spare = Counter((path, key) for path, key, _ in held) - Counter((path, key) for path, key, _ in _asserting(after or {}))
    dropped = {(path, was) for path, _, sign, _, was in rows if sign == "-"}
    removals = []
    for path, key, numbers in held:
        if spare[path, key] and all((path, n) in dropped and n not in excused.get(path, ()) for n in numbers):
            spare[path, key] -= 1
            removals.append((path, key, numbers))
    # a copy goes only to a file still net down, so a statement edited in place takes none, and first to the file that gained the fewest
    # assertions, a deleted one gaining none. shortcut: greedy, so two files that both gain some can contend for a copy; match them when one is refused
    tally = Counter((path, sign) for path, line, sign, text, was in rows if ASSERT.search(text)
                    and (was not in excused.get(path, ()) if sign == "-" else ("+", path, line) not in counted))
    short = Counter({path: tally[path, "-"] - tally[path, "+"] for path, _ in tally})
    removals.sort(key=lambda removal: tally[removal[0], "+"])
    for was, made in ((set(), set()), modules):  # equal copies first, so a renamed match takes none of them
        left = []
        for path, key, numbers in removals:
            hit = next((i for i, (_, other, _) in enumerate(new) if short[path] > 0 and _renamed(key, other, was, made)), None)
            if hit is None:
                left.append((path, key, numbers))
                continue
            to, _, came = new.pop(hit)
            short[path] -= len(numbers)
            counted.update([("-", path, n) for n in numbers] + [("+", to, n) for n in came])
        removals = left
    unmatched = {}
    for path, key, _ in removals if added else []:
        unmatched.setdefault(path, []).append(" ".join(key[0].split())[:120])
    for path, line, sign, text, was in rows:
        test = TEST_FILE.search(path)
        if sign == "+" and test and SKIP.search(text) and (path, line) not in followed:
            found.append(f"{path}:{line} adds a skip")
        if sign == "+" and (test or VALIDATION_FILE.search(path)) and OR_TRUE.search(text) and (path, line) not in guarded:
            found.append(f"{path}:{line} adds || true to a test command")
        if test and ASSERT.search(text) and not (sign == "-" and was in excused.get(path, ())) \
                and (sign, path, was if sign == "-" else line) not in counted:
            first, net, olds = lost.get(path, (None, 0, []))
            if sign == "-" and first is None:
                first = line
            lost[path] = (first, net + (1 if sign == "-" else -1), olds + [was] * (sign == "-"))
    if net_code <= 0:
        found += [f"{path}:{first} removes {net} assertion(s) without removing the code they cover"
                  + (f", unmatched in the new test files: {' | '.join(unmatched[path])}" if path in unmatched else "")
                  + _entries(path, olds, before, after, area)
                  for path, (first, net, olds) in lost.items() if net > 0]
    return found


def weakening(wt: Path, since: str, body: str) -> tuple[str, list[str]]:
    """(the refusal of the commit since `since` for a weakened test, or "", the tests the story names that it deletes whole). The drain's loop asks it
    of the merge base before the reader, and land asks it of the base it rebased on."""
    area, declared = intake.files_area(body), intake.removed_tests(body)
    # a Removes tests entry excuses a test only in a file the Files area lists by name, and a test file listed nowhere there refuses the commit (#1484)
    cuts = intake.removed_assertions(body)
    unlisted = [p for p in dict.fromkeys(entry.partition("::")[0] for entry in declared) if p not in area]
    gone, excused = _removed_whole(wt, since, declared)
    found = [f"{p} is on the Removes tests line and the Files area does not list it" for p in unlisted]
    found += [f"{p} is on the Removes assertions line and the Files area does not list it"
              for p in dict.fromkeys(entry.partition("::")[0] for entry in cuts) if p not in area]
    changed = [line.split("\t", 1) for line in gitfiles.run(wt, "diff", "--no-renames", "--name-status", since, "HEAD").stdout.splitlines()]
    added = {p: gitfiles.run(wt, "show", f"HEAD:{p}").stdout for s, p in changed if s == "A" and COLLECTED.search(p)}
    left = [(s, p) for s, p in changed if s != "A" and p.endswith(".py") and TEST_FILE.search(p)]
    before = {p: gitfiles.run(wt, "show", f"{since}:{p}").stdout for _, p in left}
    after = {p: gitfiles.run(wt, "show", f"HEAD:{p}").stdout for s, p in left if s != "D"}
    # shortcut: a module goes by its file's name, so a new package's folder name is none; upgrade when a move into a package is refused
    modules = tuple({Path(p).stem for p in paths if p.endswith(".py")}
                    for paths in (gitfiles.run(wt, "ls-tree", "-r", "--name-only", since).stdout.splitlines(), [p for s, p in changed if s == "A"]))
    rows = _changed_lines(gitfiles.run(wt, "diff", "--no-renames", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/", "-U0", since, "HEAD").stdout)
    for path, numbers in _cut_assertions(wt, since, [c for c in cuts if c.partition("::")[0] in area], rows).items():
        excused.setdefault(path, set()).update(numbers)
    guarded, unguarded = _guards(wt, since, rows, changed)
    followed = _followed_skips(wt, since, rows) | _shared_skips(wt, since, rows, changed) | _moved_skips(rows, changed)
    found += unguarded + weakened(rows, excused, before, added, after, modules, followed, guarded, area)
    return f"Refused: this commit weakens a test, so nothing landed: {'; '.join(found)}." if found else "", gone


def _bodies(source: str) -> dict[str, str]:
    """{name: its stripped lines below the def line} of each test function in a Python file, so a moved or renamed test keeps its body."""
    lines, found = source.split("\n"), {}
    for name, (first, last) in (_test_functions(source) or {}).items():
        if name.split("::")[-1].startswith("test"):
            held = [line.strip() for line in lines[first - 1:last]]
            found[name] = "\n".join(held[next((i for i, line in enumerate(held) if re.match(r"(?:async\s+)?def\b", line)), 0) + 1:])
    return found


def unproven(wt: Path, since: str, body: str) -> str:
    """The refusal of a commit that adds a test that passes on `since`, or "". A test a `Pins behavior: file::test` line names guards behavior that
    already worked, and one whose body a changed test file held on the base has moved, so neither runs (#2446).
    shortcut: each test runs alone as `python3 -m unittest` from its folder, as smoke_runner runs it; upgrade when a repo's tests need another runner."""
    pins = {tuple(t.split("::", 1)) for t in intake.named_tests(intake.PINS, body)}
    changed = [line.split("\t", 1) for line in gitfiles.run(wt, "diff", "--no-renames", "--name-status", since, "HEAD").stdout.splitlines()]
    tests = [(s, p) for s, p in changed if COLLECTED.search(p)]
    old = {p: _bodies(gitfiles.run(wt, "show", f"{since}:{p}").stdout) for s, p in tests if s != "A"}
    was = {text for bodies in old.values() for text in bodies.values()}
    new = {p: gitfiles.run(wt, "show", f"HEAD:{p}").stdout for s, p in tests if s != "D"}
    added = [(p, name) for p, source in new.items() for name, text in _bodies(source).items() if name not in old.get(p, {}) and text not in was
             and not any(f == p and (n == name or name.endswith(f"::{n}")) for f, n in pins)]
    if not added:
        return ""
    passing = []
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp, "base")
        if gitfiles.run(wt, "worktree", "add", "-q", "--detach", str(base), since).returncode:
            return f"Refused: the base {since} could not be checked out to run the added tests on, so nothing landed."
        try:
            link_venv(_main_checkout(wt) or wt, base)
            for p, name in added:
                (base / p).parent.mkdir(parents=True, exist_ok=True)
                (base / p).write_text(new[p], encoding="utf-8")
                try:
                    run = subprocess.run(["python3", "-m", "unittest", "-b", f"{Path(p).stem}.{name.replace('::', '.')}"],
                                         cwd=(base / p).parent, capture_output=True, timeout=agent_loop.VALIDATE_TIMEOUT)
                except (OSError, subprocess.SubprocessError):
                    continue
                if run.returncode == 0:
                    passing.append(f"{p}::{name}")
        finally:
            gitfiles.run(wt, "worktree", "remove", "--force", str(base))
    return (f"Refused: {', '.join(passing)} passes on the code before this commit, so it tests no change and nothing landed. Make it fail on the "
            "old code, or name it on a Pins behavior line when it guards behavior that already worked.") if passing else ""


CUT_LINE = re.compile(r"^\W*Deletes:[ \t]*(?!(?:none|nothing)\b)\S", re.I | re.M)


def growth(wt: Path, since: str, body: str) -> str:
    """The refusal of a story with a Deletes line whose commits add more lines than they remove in all tracked files, or ""."""
    if not CUT_LINE.search(body or ""):
        return ""
    rows = [line.split("\t") for line in gitfiles.run(wt, "diff", "--no-renames", "--numstat", since, "HEAD").stdout.splitlines()]
    rows = [(int(a), int(d), p) for a, d, p in rows if a.isdigit() and d.isdigit()]
    net = sum(a - d for a, d, _ in rows)
    if net <= 0:
        return ""
    grew = ", ".join(f"{p} (+{a - d})" for a, d, p in rows if a > d)
    return f"Refused: this story declares a Deletes line and adds {net} net line(s), so nothing landed. Files that grew: {grew}."


def unplanned(wt: Path, since: str, body: str) -> str:
    """The refusal of a commit that adds a file no Creates line names, or "". A test file named for a created module belongs to it (#2444)."""
    planned = intake.creates(body)
    stems = {Path(p).stem for p in planned if p.endswith(".py")}
    added = gitfiles.run(wt, "diff", "--no-renames", "--name-only", "--diff-filter=A", since, "HEAD").stdout.splitlines()
    extra = [p for p in added if p not in planned and not (TEST_FILE.search(p) and Path(p).stem.removeprefix("test_") in stems)]
    return (f"Refused: this commit adds {', '.join(extra)}, which no Creates line names, so nothing landed. "
            "Put the code in an existing file, or add a Creates line with its Fit reason.") if extra else ""


def land(wt: Path, story: str, log, body: str | None) -> tuple[str, str]:
    """Run the landing recipe in wt, writing to log. Returns (result word, short sha). body is the story's body, None when it could not be read."""
    word, why = refusal(wt)
    if word:
        log.write(why + "\n")
        return word, ""
    main = _main_checkout(wt)
    if main and main != wt and link_venv(main, wt):
        log.write(f"linked the dependency folders of {main} into {wt}\n")
    base = agent_loop.default_branch(wt)
    if body is None:
        log.write(f"Refused: story #{story} could not be read over REST, so its Files area is unknown and nothing landed.\n")
        return "scope-unchecked", ""
    area = intake.files_area(body)
    deadline, attempt, told = time.monotonic() + BUDGET, 0, set()
    head = gitfiles.run(wt, "rev-parse", "HEAD").stdout.strip()  # the branch's own commits, put back when the squashed commit conflicts (#1585)

    def rebased() -> bool:
        """Squash and rebase on the fetched base and check the commit. True when its tree has a pass on record. Raises _Stop on a refusal."""
        if not squash(wt, story, log):
            raise _Stop("squash-failed")
        if not _run(wt, log, "git", "rebase", f"origin/{base}"):
            _run(wt, log, "git", "rebase", "--abort")
            _run(wt, log, "git", "reset", "-q", "--keep", head)
            raise _Stop("rebase-conflict")
        # a file outside the Files area is named and still lands: refusing it made every restart repeat the edit, and the reader judges it (#1073)
        outside = [p for p in gitfiles.run(wt, "diff", "--name-only", "--no-renames", f"origin/{base}", "HEAD").stdout.splitlines()
                   if area and not intake.in_area(p, area)]
        if outside:
            names = ", ".join(outside)
            log.write(f"Note: this commit changes {names}, outside story #{story}'s Files area ({', '.join(area)}).\n")
            _story_comment(wt, story, f"This commit changes files outside the Files area: {names}. The Files area is {', '.join(area)}.", told, log)
        refused, gone = weakening(wt, f"origin/{base}", body)
        if refused:
            log.write(refused + "\n")
            raise _Stop("weakened-test")
        grown = growth(wt, f"origin/{base}", body)
        if grown:
            log.write(grown + "\n")
            raise _Stop("cut-grew")
        extra = area and unplanned(wt, f"origin/{base}", body)
        if extra:
            log.write(extra + "\n")
            raise _Stop("unplanned-file")
        weak = unproven(wt, f"origin/{base}", body)
        if weak:
            log.write(weak + "\n")
            raise _Stop("unproven-test")
        if gone:
            names = ", ".join(gone)
            log.write(f"Removed tests that story #{story} names: {names}.\n")
            _story_comment(wt, story, f"This commit removes the tests the story names: {names}.", told, log)
        tree = gitfiles.run(wt, "rev-parse", "HEAD^{tree}").stdout.strip()
        passed = validated.recorded_pass(tree) if tree else None  # a pass on record for this tree stands; a rebase that changed it has none (#910)
        if passed:
            log.write(f"--- tree {tree[:12]} passed validation at {passed['time']}, so land reuses that record and does not validate again\n")
        return bool(passed)

    def waited(seconds: float) -> bool:
        """After a wait for a turn, validate what the base holds now, and leave the wait out of the retry budget."""
        nonlocal deadline
        deadline += seconds
        _run(wt, log, "git", "fetch", "-q", "origin")
        return not _run(wt, log, "git", "merge-base", "--is-ancestor", f"origin/{base}", "HEAD") and rebased()

    while attempt < TRIES or time.monotonic() < deadline:
        if attempt >= TRIES:
            log.write("--- main moved again, waiting to retry\n")
            log.flush()
            time.sleep(PAUSE)
        attempt += 1
        _run(wt, log, "git", "fetch", "-q", "origin")
        try:
            if not rebased() and not _validates(wt, log, after_wait=waited):
                _run(wt, log, "git", "reset", "-q", "--keep", head)  # the branch's own commits, not the one squashed commit
                return "validate-failed", ""
        except _Stop as stop:
            _run(wt, log, "git", "reset", "-q", "--keep", head)
            return stop.args[0], ""
        _run(wt, log, "git", "fetch", "-q", "origin")
        if not _run(wt, log, "git", "merge-base", "--is-ancestor", f"origin/{base}", "HEAD"):
            continue
        if _run(wt, log, "git", "push", "origin", f"HEAD:{base}", env={**os.environ, "ALLOW_BRANCH_PUSH": "1"}):  # land pushes only its own landing branch, which may be the owner's engineBranch (#1293)
            sha = gitfiles.run(wt, "rev-parse", "--short", "HEAD").stdout.strip()
            pending_step(wt, story, body, log)
            return "pushed", sha
        _run(wt, log, "git", "fetch", "-q", "origin")
        if _run(wt, log, "git", "merge-base", "--is-ancestor", f"origin/{base}", "HEAD"):
            return "push-failed", ""  # main did not move, so the push error in the log is the reason (#851)
    return "main-kept-moving", ""


def stack(items: list[tuple[Path, str]]) -> bool:
    """Stack the commits of several finished stories on the landing branch in a scratch worktree, run the repo's quick validation once on the stack,
    and record that pass for the tree after each story, so each story's own land reuses it and validates nothing again. The stories' worktrees are
    never touched. A story whose commits conflict with the stack is left out and lands alone. Returns True when two or more stories stacked and the
    stack passed. On False nothing is recorded, so each land validates its own story.
    shortcut: a pass is recorded for each intermediate tree without running it, since the tip's pass covers them, and a story that breaks only a
    middle tree lands anyway; upgrade when the landing branch must pass at every commit."""
    main, base = _main_checkout(items[0][0]), agent_loop.default_branch(items[0][0])
    if not main:
        return False
    with tempfile.TemporaryDirectory(prefix="land-stack-") as tmp:
        scratch = Path(tmp)
        gitfiles.run(main, "fetch", "-q", "origin")
        if gitfiles.run(main, "worktree", "add", "--detach", tmp, f"origin/{base}").returncode:
            return False
        try:
            trees: list[str] = []
            for wt, story in items:
                first = gitfiles.run(wt, "merge-base", "HEAD", f"origin/{base}").stdout.strip()
                head = gitfiles.run(wt, "rev-parse", "HEAD").stdout.strip()
                if not first or not head or gitfiles.run(scratch, "cherry-pick", f"{first}..{head}").returncode:
                    gitfiles.run(scratch, "cherry-pick", "--abort")
                    print(f"Story #{story} does not stack on the others, so it lands alone.")
                    continue
                trees.append(gitfiles.run(scratch, "rev-parse", "HEAD^{tree}").stdout.strip())
            if len(trees) < 2:
                return False
            link_venv(main, scratch)
            passed, tail = agent_loop.validate(scratch)
            print(f"A batch of {len(trees)} stories {'passed' if passed else 'failed'} its one validation." + ("" if passed else f"\n{tail}"))
            if passed:
                for tree in trees[:-1]:
                    validated.record(scratch, tree)
            return passed
        finally:
            gitfiles.run(main, "worktree", "remove", "--force", tmp)


def cleanup(wt: Path) -> list[str]:
    """Delete a landed story's worktree, local branch and remote branch. Returns one line per thing removed or kept and why.
    Nothing is removed while the worktree has uncommitted changes or a commit that is not on origin/main, and main is never touched."""
    branch = gitfiles.run(wt, "branch", "--show-current").stdout.strip()
    main = _main_checkout(wt)
    if main is None or gitfiles.run(wt, "merge-base", "--is-ancestor", "HEAD", f"origin/{agent_loop.default_branch(wt)}").returncode != 0:
        return [f"Kept {wt}: it has commits that are not on origin/{agent_loop.default_branch(wt)}."]
    if gitfiles.run(wt, "status", "--porcelain").stdout.strip():
        return [f"Kept {wt}: it has uncommitted changes."]
    lines = []
    gone = gitfiles.run(main, "worktree", "remove", str(wt))
    lines.append(f"Removed worktree {wt}." if gone.returncode == 0 else f"Kept {wt}: {gone.stderr.strip()[:100]}")
    if gone.returncode != 0 or not branch or branch in {"main", "master", "develop"}:
        return lines
    if gitfiles.run(main, "branch", "-D", branch).returncode == 0:
        lines.append(f"Deleted local branch {branch}.")
    if gitfiles.run(main, "ls-remote", "--exit-code", "--heads", "origin", branch).returncode == 0:
        done = gitfiles.run(main, "push", "origin", "--delete", branch)
        lines.append(f"Deleted remote branch {branch}." if done.returncode == 0 else f"Remote branch {branch} stays: {done.stderr.strip()[:100]}")
    return lines


def _repo_name(wt: Path) -> str:
    main = _main_checkout(wt)
    return (main or wt).name


@contextlib.contextmanager
def _claim(lock: Path):
    """Hold the story's lock while the block runs. Yields "" once it is held here, else the pid of the land that holds it. The kernel drops a
    flock when its holder exits, so no lock goes stale. The file stays, since removing it would let two lands each lock their own copy."""
    with open(lock, "a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.seek(0)
            yield handle.read().strip() or "unknown"
            return
        handle.truncate(0)
        handle.write(str(os.getpid()))
        handle.flush()
        yield ""


def _stamp(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def log_chat_build(wt: Path, story: str, session: str, size: str, began: float) -> None:
    """Write a chat build's run-log rows: claimed, the lead thread's tokens, one row per subagent transcript, and landed. The tokens run from BEGAN (the branch's first
    reflog entry) to now, less what the session's earlier landings counted, so each message is in one story.
    The rows carry no cost_usd, since a transcript holds no price, and a `round` so status counts their tokens. Each names the repo's GitHub origin as `slug`, when it has one."""
    key, repo = f"story-{story}", _repo_name(wt)
    agent_loop.STORY_SIZE[key] = size
    slug = repo_state.origin(wt)
    named = {"slug": slug} if slug else {}
    agent_loop.log_stage(key, repo, "claimed", runner="thread", at=_stamp(began), **named)  # the claim is when the window began, so time to land is not zero
    lead = usage_sessions.transcript(session)
    if lead:
        from lib import cmd_status  # local import: only a chat landing reads the whole history

        try:
            with failure_log.locked(failure_log.home() / "chat-tokens"):  # a second landing waits, then reads the rows this one wrote
                # one token row for the lead transcript and each subagent transcript that has messages no earlier row of the session counted. The count starts at the
                # latest earlier landing, and also takes what lies from BEGAN to the first counted moment, as when this branch is older than the one that landed first.
                earlier = [r for r in cmd_status.kept_rows() if r.get("session") == session and "from" in r]  # a headless round names its session and covers no span (#1660)
                counted = (min(r["from"] for r in earlier), max(r["until"] for r in earlier)) if earlier else None
                start, end, seen = min(began, counted[1]) if counted else began, time.time(), set()
                for runner, path in [("thread", lead), *(("subagent", p) for p in sorted((lead.parent / session / "subagents").rglob("*.jsonl")))]:  # a workflow's agents sit a folder deeper
                    tokens = usage_sessions.usage_between(path, start, end, counted, seen)
                    if tokens["model"]:
                        agent_loop.append_run_log({"story": key, "repo": repo, "size": size, **named, "runner": runner, "session": session, "round": 1,
                                                   "at": _stamp(end), "from": start, "until": end, **tokens})
        except (OSError, ValueError) as err:
            print(f"No token row was written for story #{story}, because the run log could not be read or locked ({err}).")
    agent_loop.log_stage(key, repo, "landed", started_at=began, runner="thread", **named)


def _began(wt: Path) -> float:
    """When the worktree's branch got its first reflog entry, as epoch seconds; now when it has none."""
    entries = gitfiles.run(wt, "reflog", "show", "--date=unix", "--format=%gd", "HEAD").stdout.split()  # HEAD@{seconds}: the entry's own time, not its commit's
    return float(entries[-1].partition("{")[2].rstrip("}")) if entries else time.time()


def command_land(argv: list[str]) -> int:
    session = ""
    if len(argv) == 4 and argv[2] == "--session":
        session, argv = argv[3], argv[:2]
    if len(argv) != 2 or argv[0].startswith("-") or not argv[1].lstrip("#").isdigit() or not (Path(argv[0]) / ".git").exists():
        print(USAGE)
        return 2
    wt, story = Path(argv[0]).resolve(), argv[1].lstrip("#")
    (folder := failure_log.home() / "land").mkdir(parents=True, exist_ok=True)
    began = _began(wt)
    key = f"{_repo_name(wt)}-{story}"
    path = folder / f"land-{key}.log"
    with _claim(folder / f"land-{key}.lock") as running:
        if running:
            print(f"A land for story #{story} is already running (pid {running}). Its log: {path}")
            return 1
        with path.open("w") as log:
            body = story_body(wt, story)
            result, sha = land(wt, story, log, body)
            line = f"RESULT {result} {sha}".strip()
            log.write(line + "\n")
    print(f"{line} (log: {path})")
    if session and result == "pushed":
        log_chat_build(wt, story, session, intake.size_of({"body": body or ""}), began)
    if result in ("dirty-worktree", "no-validate"):
        print(refusal(wt)[1])
    if result != "pushed":
        print(f"No branch was pushed. The work stays in {wt}.")
        return 1
    root, branch = _main_checkout(wt) or OC_ROOT, agent_loop.default_branch(wt)  # read before cleanup removes the worktree
    for line in cleanup(wt):
        print(line)
    behind, state, moved = maintain.fast_forward(root, fetch=True, branch=branch)  # the story's own repo, never OliverCode's checkout (#1012)
    if moved:
        print(f"Main checkout fast-forwarded {behind} commit(s).")
    elif behind:
        print(f"Main checkout left alone: {behind} commit(s) behind origin/{branch} and {state}.")
    return 0


def _rehearse_upgrade(repo: Path, wt: Path, head: str) -> tuple[bool, str]:
    """(passed, output) of the update a main user runs, rehearsed to head in a sandbox HOME by scripts/qa/rehearse-upgrade.sh."""
    try:
        ran = subprocess.run(["bash", str(wt / "scripts" / "qa" / "rehearse-upgrade.sh"), str(repo), head], capture_output=True, text=True, timeout=900)
    except (OSError, subprocess.TimeoutExpired) as err:
        return False, f"the rehearsal could not run: {err}"
    return ran.returncode == 0, (ran.stdout + ran.stderr).strip()


def _ci_refusal(slug: str, sha: str) -> str:
    """The check and its state when CI has not passed on sha, else ""."""
    try:
        out = _gh(f"repos/{slug}/commits/{sha}/check-runs?per_page=100", "--paginate", "--jq", ".check_runs[] | tojson")
        runs = None if out is None else [json.loads(line) for line in out.splitlines()]
    except ValueError:
        runs = None
    if runs is None:
        return f"Refused: CI on {sha[:8]} could not be read, so nothing was promoted."
    for r in runs:
        if r.get("status") != "completed" or r.get("conclusion") not in ("success", "neutral", "skipped"):
            return f"Refused: CI check {r.get('name')} is {r.get('conclusion') or r.get('status')} on {sha[:8]}, so nothing was promoted."
    return "" if runs else f"Refused: CI has no check on {sha[:8]}, so nothing was promoted."


def _p0_refusal(slug: str) -> str:
    """The refusal naming every open P0 story, or when the open stories cannot be read, else ""."""
    issues = open_issues.fetch(slug) if slug else None
    if issues is None:
        return "Refused: the open stories could not be read, so nothing was promoted."
    p0 = [f"#{i['number']}" for i in issues if open_issues.priority(i) == "P0"]
    return f"Refused: P0 stories are open ({', '.join(p0)}), so nothing was promoted." if p0 else ""


def _unread(wt: Path) -> int | None:
    """How many files the audit ledger has not marked since they changed. None when the ledger cannot be read."""
    try:
        out = subprocess.run([sys.executable, str(OC_ROOT / "skills" / "audit" / "scripts" / "audit_ledger.py"), str(wt), "--pending"], capture_output=True, text=True, timeout=120).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"^pending: (\d+) of", out, re.M)
    return int(m.group(1)) if m else None


def _size_goal(slug: str) -> int | None:
    """The line limit in an open epic's `Size goal: at most N lines`, else None. An epic carries the epic label or a `Work type: Epic` line (#2456)."""
    epics = [i.get("body") or "" for i in (open_issues.fetch(slug) if slug else None) or []
             if re.search(r"Work type:\s*Epic\b", i.get("body") or "") or any((l.get("name") if isinstance(l, dict) else l) == "epic" for l in i.get("labels") or [])]
    m = re.search(r"Size goal:\s*at most ([\d,]+) lines", "\n".join(epics))
    return int(m.group(1).replace(",", "")) if m else None


def _size_refusal(wt: Path, slug: str) -> str:
    """The refusal when the audit has not read every changed file or the tracked lines pass the open epic's goal, else a line with both figures."""
    unread = _unread(wt)
    if unread is None:
        return "Refused: the audit ledger could not be read, so nothing was promoted."
    if unread:
        return f"Refused: {unread} files changed since the audit read them, so nothing was promoted. List them: python3 skills/audit/scripts/audit_ledger.py --pending"
    names = gitfiles.run(wt, "ls-files", "-z").stdout.split("\0")
    lines = sum((wt / n).read_bytes().count(b"\n") for n in names if n and (wt / n).is_file())
    goal = _size_goal(slug)
    if goal is not None and lines > goal:
        return f"Refused: the tracked files hold {lines} lines, over the epic's goal of {goal}, so nothing was promoted."
    return f"No file is unread since it changed, and the tracked files hold {lines} lines" + (f", within the epic's goal of {goal}." if goal is not None else ".")


def promote(repo: Path) -> int:
    """Fast-forward main to staging's head after CI, the upgrade rehearsal and one validation within bug_speed.VALIDATION_BUDGET seconds, so every story keeps its own commit, and label each story it carries `on-main`.
    The stories closed when they landed on staging, so none is reopened or closed again. Everything that can refuse runs before the push, so a
    refusal leaves main, staging and every label as they were. It refuses on an open P0 story, on files the audit has not read since they changed, on tracked lines over the open epic's size goal, and tags main's old head archive/main-DATE before the push. A label write GitHub refuses after the push is queued for `gh-limit replay`."""
    staging, slug = local_config.setting("engineBranch") or "", _story_slug(repo)
    if not staging or not agent_loop.is_engine_repo(repo):
        print("Refused: promote moves the owner's engineBranch to main, and this machine's settings name none for this repo.")
        return 1
    if slug and run_lock.active(slug):
        print("Refused: a drain is running in this repo, which would slow the timing. Stop it or wait until it ends.")
        return 1
    if gitfiles.run(repo, "fetch", "-q", "origin").returncode:
        print("Refused: git fetch origin failed, so staging and main are unknown.")
        return 1
    main = "main"  # shortcut: promote targets main by name, the story's own word for it; upgrade when a repo promotes to another branch
    if gitfiles.run(repo, "merge-base", "--is-ancestor", f"origin/{main}", f"origin/{staging}").returncode:
        print(f"Refused: origin/{main} has a commit origin/{staging} lacks, so nothing was pushed. Merge {main} into {staging} first.")
        return 1
    ahead = gitfiles.run(repo, "log", "--reverse", "--no-merges", "--format=%s", f"origin/{main}..origin/{staging}").stdout.splitlines()
    if not ahead:
        print(f"origin/{staging} holds nothing that origin/{main} lacks, so nothing was promoted.")
        return 0
    head = gitfiles.run(repo, "rev-parse", f"origin/{staging}").stdout.strip()
    why = _p0_refusal(slug) or _ci_refusal(slug, head)
    if why:
        print(why)
        return 1
    stories = list(dict.fromkeys(m.group(1) for s in ahead if (m := re.search(r"\(#(\d+)\)\s*$", s))))
    with tempfile.TemporaryDirectory(prefix="olivercode-promote-") as tmp:
        wt = Path(tmp)
        try:
            if gitfiles.run(repo, "worktree", "add", "-q", "--detach", str(wt), head).returncode:
                print("Refused: a worktree for the promotion could not be made.")
                return 1
            link_venv(repo, wt)
            audited = _size_refusal(wt, slug)
            print(audited)
            if audited.startswith("Refused"):
                return 1
            rehearsed, said = _rehearse_upgrade(repo, wt, head)
            if not rehearsed:
                print(f"Refused: a main user's update to {staging} fails in a sandbox, so nothing was promoted.\n{said}")
                return 1
            began: list[float] = []  # filled once the run holds its turn, so a wait is not timed (#1714)
            passed, tail = agent_loop.validate(wt, lambda: began.append(time.monotonic()))
            if not passed:
                print(f"Refused: the repo's validation failed on {staging}, so nothing was promoted. Failing gate output:\n{tail}")
                return 1
            took, limit = time.monotonic() - began[0], bug_speed.VALIDATION_BUDGET
            if took > limit:
                print(f"Refused: the validation of {staging} took {math.ceil(took)} seconds, over the {limit}-second limit, so nothing was promoted.")
                return 1
            env = {**os.environ, "ALLOW_BRANCH_PUSH": "1"}
            old = gitfiles.run(repo, "rev-parse", f"origin/{main}").stdout.strip()
            archive = f"archive/{main}-{time.strftime('%Y-%m-%d')}"
            if subprocess.run(["git", "-C", str(wt), "push", "origin", f"{old}:refs/tags/{archive}"], env=env, capture_output=True, text=True).returncode:
                print(f"The tag {archive} could not be pushed, so main's old head is tagged {archive}-{old[:8]}.")
                archive += f"-{old[:8]}"  # the day's tag may be taken by an earlier promote, so this one takes a name of its own
                if subprocess.run(["git", "-C", str(wt), "push", "origin", f"{old}:refs/tags/{archive}"], env=env, capture_output=True, text=True).returncode:
                    print(f"Refused: the tag {archive} could not be pushed at main's old head, so main was not moved and nothing was promoted.")
                    return 1
            if subprocess.run(["git", "-C", str(wt), "push", "origin", f"{head}:refs/heads/{main}"], env=env, capture_output=True, text=True).returncode:
                print(f"Refused: origin/{main} moved or rejected the push, so nothing was promoted. Run promote again.")
                return 1
            names = ", ".join(f"#{n}" for n in stories) or "no numbered story"
            print(f"{main} fast-forwarded to {head[:8]}, which carries {names}.")
            unlabeled = [n for n in stories if _gh(f"repos/{slug}/issues/{n}/labels", "-f", "labels[]=on-main") is None]
            if unlabeled:
                try:
                    for n in unlabeled:
                        gh_budget.enqueue(["gh", "api", f"repos/{slug}/issues/{n}/labels", "-f", "labels[]=on-main"], cwd=str(repo))
                except OSError:
                    print("These stories lack on-main (GitHub may be rate limited; queue with `olivercode gh-limit queue -- gh ...`): " + ", ".join(f"#{n}" for n in unlabeled))
                    return 1
                print(f"{len(unlabeled)} refused on-main label write(s) are queued: send them with `olivercode gh-limit replay`.")
                return 0
            print(f"{len(stories)} stories carry on-main.")
            return 0
        finally:
            gitfiles.run(repo, "worktree", "remove", "--force", tmp)


def command_promote(argv: list[str]) -> int:
    if argv:
        print("Usage: olivercode promote")
        return 2
    top = gitfiles.run(Path.cwd(), "rev-parse", "--show-toplevel").stdout.strip()
    if not top:
        print("Refused: promote runs inside the OliverCode checkout.")
        return 1
    return promote(Path(top))
