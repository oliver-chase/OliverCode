"""Launcher command `land`: `olivercode land WORKTREE STORY` puts a story's commit on origin/main.

It squashes a branch of several commits into one whose message is the first commit's title and the story number, adds that number to a lone commit that names no story, rebases that on origin/main, so a merge of main on the branch keeps its resolution, runs the repo's validation up to twice unless a passing run already recorded the same tree, pushes the landing branch and retries up to four times when main moves. After a push it fast-forwards the main
checkout when that is clean and prints how far behind an edited or diverged one is. The log is ~/.olivercode/land/land-REPO-N.log (under OLIVERCODE_HOME when set) and ends
with `RESULT pushed SHA`, `RESULT rebase-conflict`, `RESULT validate-failed`, `RESULT
squash-failed` (the commits could not be squashed), `RESULT dirty-worktree` (uncommitted files),
`RESULT no-validate` (no validation command), `RESULT cut-grew` (a Deletes story whose commits
grow the files it names, or, where docs/LIMITS.json holds a ceiling, a story whose net lines pass
its `Adds: about N lines` line; growth without one only warns),
`RESULT unplanned-file` (an added file no
Creates line names, other than
the test file of a created module), `RESULT unproven-test` (an added test that passes on the base,
unless a `Pins behavior: file::test` line names it), `RESULT push-failed` (the push failed while
main stood still) or `RESULT main-kept-moving` (a land keeps retrying with a short pause for ten
minutes while main moves and each rebase is clean). A second land for a story that is already
running refuses.
A tree that passed before the rebase is not validated again when the commits the rebase picked
up change none of the story's files, the tests that import them or the modules those import.
A commit that changes a file outside its story's Files area lands and the story gets a comment naming the files; a commit that adds a skip or `|| true` to a test, or removes assertions without removing code, ends with `RESULT weakened-test`, except a signal guard in a stop function, skips rewritten as one name and skips moved with a deleted test file into a new one and an assertion moved into an existing test file the commit edits; a story that cannot be read over REST ends with `RESULT scope-unchecked`.
A story's `Removes tests: file::test` line lets that test go when the commit deletes it whole and the Files area lists its file; the log and a story comment name it. A `Removes assertions: file::test` line lets the first assertion the commit cuts from that test go when the test stays and the Files area lists its file; a second cut, or a file the area omits, refuses.
A pushed story whose body has a section headed `After landing` or `Machine step` gets one open owner-queue line naming the step, and the land prints and logs it, unless the section starts with `Nothing`.

A landed story is cleaned up here: the worktree, the local branch and the remote branch are deleted. Work that did not land
stays in its worktree, and no branch is pushed for it.
`promote` in this module moves the owner's staging branch to main after CI, the upgrade rehearsal and one validation, and refuses before the push on an open P0 story, unread audit files or tracked lines over the size goal.
"""

from __future__ import annotations

import contextlib
import fcntl
import functools
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from lib import agent_loop, backlog_setup, bug_speed, cmd_owner, failure_log, gh_budget, intake, land_gate, limits, local_config, maintain, open_issues, repo_gates, repo_state, run_lock, run_scope, usage_sessions, validated
from lib.validate_gates import PROGRESS  # the lines that also print on the terminal while a land validates (#776)
from lib.limits import TEST_FILE
from lib.local_config import OC_ROOT
from lib import gitfiles

TRIES = 4
BUDGET = 600  # seconds a land keeps retrying after TRIES clean rebases while main keeps moving (#784)
PAUSE = 5
USAGE = "Usage: olivercode land WORKTREE STORY [--session SESSION_ID]"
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
                agent_loop.log_validation(wt, waited, time.monotonic() - began, code, tail, text, "landing")
                if code == 0:
                    validated.record(wt, gitfiles.out(wt, "rev-parse", "HEAD^{tree}").strip())
                    return True
        log.write("--- validate failed, rerun\n")
        log.flush()
    return False


def _imports(text: str, names: set[str]) -> bool:
    """Whether an import statement in the Python source `text` names one of `names`."""
    start = r"^\s*(?:from|import)\b(?:[^(\n]*\([^)]*?|.*?)\b"
    return any(re.search(rf"{start}{re.escape(n)}\b", text, re.M) for n in names)


def validate_tests(wt: Path, base: str) -> list[str]:
    """The test files validation runs alone for a story: the tests/test_*.py files a diff from `base` changes, and those that import a changed
    .py file. [] so the full validation runs when the repo's validation is not scripts/validate.sh or no test is touched. A run of them
    records no pass, so the landing still runs the full suite once.
    shortcut: an import is matched by its module name on an import line, upgrade when a test reaches code through a name it does not import."""
    if agent_loop.validation_command(wt) != ["bash", "scripts/validate.sh"]:
        return []
    changed = gitfiles.run(wt, "diff", "--name-only", "--no-renames", base, "HEAD").stdout.split()
    names = {Path(p).stem for p in changed if p.endswith(".py")}
    found = []
    for test in sorted(Path(wt, "tests").glob("test_*.py")):
        rel = f"tests/{test.name}"
        text = test.read_text(encoding="utf-8", errors="replace") if names and rel not in changed else ""
        if rel in changed or _imports(text, names):
            found.append(rel)
    return found


def link_venv(main: Path, wt: Path) -> bool:
    """Link the main checkout's .venv and node_modules into a new worktree so validation finds the repo's interpreter and
    dependencies, and the node_modules of each package folder one level down (#2564). Returns True when it linked any. A repo without a folder, or a worktree that already has one, is left alone."""
    linked = False
    nested = sorted(f"{d.name}/node_modules" for d in wt.iterdir() if (d / "package.json").is_file() and (main / d.name / "node_modules").is_dir()) if wt.is_dir() else []
    for name in (".venv", "node_modules", *nested):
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
    branch, saved = f"story/{n}", f"origin/story/{n}"  # saved work starts a bare branch
    gitfiles.run(repo, "fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/{saved}")
    def has(ref):
        return gitfiles.run(repo, "rev-parse", "-q", "--verify", ref).returncode == 0
    ahead = gitfiles.run(repo, "rev-list", "--count", f"{base}..{branch}").stdout.strip()
    if has(saved) and (not has(branch) or ahead == "0"):
        held = wt / ".git"
        moved = (gitfiles.run(wt, "reset", "-q", "--keep", saved) if held.exists()
                 else gitfiles.run(repo, "branch", "-f", branch, saved))
        if moved.returncode:
            return [f"{branch} was not moved to the saved work on {saved}"], ""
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
    stashes = ("stash", "list", "--format=%H %gs")
    before = gitfiles.run(wt, *stashes).stdout.splitlines()
    if gitfiles.run(wt, "rebase", "--autostash", base).returncode:
        gitfiles.run(wt, "rebase", "--abort")
        note += f" The branch conflicts with {base}, so it was left where it was and not rebased. {MERGE_NOTE.format(base=base, n=n)}"
    else:
        note += f" The branch was rebased onto {base}."
    for line in gitfiles.run(wt, *stashes).stdout.splitlines():
        sha, _, subject = line.partition(" ")
        if line in before or subject != "autostash":  # git keeps one that did not reapply
            continue
        kept = f"stash/story-{n}-{sha[:8]}"
        if gitfiles.run(wt, "branch", kept, sha).returncode == 0:
            maintain.drop_stash(wt, sha)
            note += (f" Uncommitted changes did not reapply, so they are saved on branch {kept} "
                     "and the conflicted files hold both sides.")
    return problems, note


def _main_checkout(wt: Path) -> Path | None:
    common = gitfiles.run(wt, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    return Path(common).parent if common else None


def squash(wt: Path, story: str, log) -> bool:
    """Replace a branch's commits since it left origin/main, or last merged it, with one commit holding the same tree, so main gains one commit per
    story and a conflict a merge commit resolved stays resolved through the rebase. Its message is the first non-merge commit's subject
    that ends in (#N), or else the first one, with the story number, passing over saved partial work, so a finished branch never reads as unfinished. A branch of one commit keeps its own message
    when its subject ends in (#N), the form placement's landing_sha reads, and else gains the number and keeps its body. Returns False when the squash failed."""
    upstream = f"origin/{agent_loop.default_branch(wt)}"
    commits = gitfiles.run(wt, "log", "--reverse", "--format=%p%x09%s", f"{upstream}..HEAD").stdout.splitlines()
    alone = len(commits) == 1
    if not commits or alone and commits[0].endswith(f"(#{story})"):
        return True
    subjects = [s for parents, _, s in (c.partition("\t") for c in commits) if " " not in parents and not s.startswith(PARTIAL)]  # two parents make a merge
    own = next((s for s in subjects if s.endswith(f"(#{story})")), subjects[0] if subjects else "")  # a range reaching past a history rewrite holds other stories' commits (#2580)
    title = re.sub(r"\s*\(#\d+\)\s*$", "", own).strip() or f"Story {story}"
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


def _bodies(source: str) -> dict[str, str]:
    """{name: its stripped lines below the def line} of each test function in a Python file, so a moved or renamed test keeps its body."""
    lines, found = source.split("\n"), {}
    for name, (first, last) in (land_gate._test_functions(source) or {}).items():
        if name.split("::")[-1].startswith("test"):
            held = [line.strip() for line in lines[first - 1:last]]
            found[name] = "\n".join(held[next((i for i, line in enumerate(held) if re.match(r"(?:async\s+)?def\b", line)), 0) + 1:])
    return found


def unproven(wt: Path, since: str, body: str) -> str:
    """The refusal of a commit that adds a test that passes on `since`, or "". A test a `Pins behavior: file::test` line names guards behavior that
    already worked, and one whose body a changed test file held on the base has moved, so neither runs (#2446). A commit that changes only tests
    has no code change for a test to prove, so it passes (#2556).
    shortcut: each test runs alone as `python3 -m unittest` from its folder, as smoke_runner runs it; upgrade when a repo's tests need another runner."""
    pins = {tuple(t.split("::", 1)) for t in intake.named_tests(intake.PINS, body)}
    changed = [line.split("\t", 1) for line in gitfiles.run(wt, "diff", "--no-renames", "--name-status", since, "HEAD").stdout.splitlines()]
    if all(land_gate.COLLECTED.search(p) or "/tests/" in f"/{p}" for _, p in changed):
        return ""
    tests = [(s, p) for s, p in changed if land_gate.COLLECTED.search(p)]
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
SMALL_GROWTH = 25  # net lines the drain declares for a story itself


def growth(wt: Path, since: str, body: str) -> str:
    """The refusal of a story whose commits grow the files its Deletes line names, or the code
    past the size it declares, or ""."""
    cut = CUT_LINE.search(body or "")
    size = limits.size_refusal(wt, since, body)
    if not cut:
        return size
    named = body[cut.start():].split("\n", 1)[0]
    rows = [line.split("\t") for line in gitfiles.run(wt, "diff", "--no-renames", "--numstat", since, "HEAD").stdout.splitlines()]
    rows = [(int(a), int(d), p) for a, d, p in rows if a.isdigit() and d.isdigit() and p in named]
    net = sum(a - d for a, d, _ in rows)
    if net <= 0:
        return size
    grew = ", ".join(f"{p} (+{a - d})" for a, d, p in rows if a > d)
    return f"Refused: this story declares a Deletes line and adds {net} net line(s), so nothing landed. Files that grew: {grew}."


def small_growth(wt: Path, branch: str, body: str) -> int:
    """The net lines since origin/`branch`, the branch the story lands on, when the size gate
    refuses them and they pass the story's Adds line, or it has none, by SMALL_GROWTH or fewer.
    Else 0, as for a story with a Deletes line, or with no Adds line under `noGrowth`."""
    since = gitfiles.out(wt, "merge-base", f"origin/{branch}", "HEAD").strip()
    declared = limits.ADDS.search(body)
    unpaid = not declared and limits.read_limits(wt).get("noGrowth")
    if CUT_LINE.search(body) or unpaid or not since or not limits.size_refusal(wt, since, body):
        return 0
    net = limits.net_lines(wt, since)
    over = net - (int(declared[1].replace(",", "")) if declared else 0)
    return net if over <= SMALL_GROWTH else 0


def unplanned(wt: Path, since: str, body: str) -> str:
    """The refusal of a commit that adds a file no Creates line names, or "". A test file named for a created module belongs to it (#2444)."""
    planned = intake.creates(body)
    stems = {Path(p).stem for p in planned if p.endswith(".py")}
    added = gitfiles.run(wt, "diff", "--no-renames", "--name-only", "--diff-filter=A", since, "HEAD").stdout.splitlines()
    extra = [p for p in added if p not in planned and not (TEST_FILE.search(p) and Path(p).stem.removeprefix("test_") in stems)]
    return (f"Refused: this commit adds {', '.join(extra)}, which no Creates line names, so nothing landed. "
            "Put the code in an existing file, or add a Creates line with its Fit reason.") if extra else ""


def land(wt: Path, story: str, log, body: str | None) -> tuple[str, str]:
    """Run the landing recipe in wt, writing to log. Returns (result word, short sha).
    body is the story's body, None when it could not be read."""
    for kept in gitfiles.run(wt, "branch", "--list", f"stash/story-{story}-*",
                             "--format=%(refname:short)").stdout.split():
        log.write(f"Uncommitted work that did not reapply is saved on branch {kept}.\n")
    word, why = refusal(wt)
    if word:
        log.write(why + "\n")
        return word, ""
    main = _main_checkout(wt)
    if main and main != wt and link_venv(main, wt):
        log.write(f"linked the dependency folders of {main} into {wt}\n")
    base = agent_loop.default_branch(wt)
    if body is None:
        log.write(f"Refused: story #{story} could not be read over REST, so its Files area is "
                  "unknown and nothing landed.\n")
        return "scope-unchecked", ""
    # the branch's own commits, put back when nothing is pushed
    head = gitfiles.run(wt, "rev-parse", "HEAD").stdout.strip()
    rebased = functools.partial(_rebased, wt, story, body, head, base, set(), log)
    deadline, attempt = time.monotonic() + BUDGET, 0
    word = "main-kept-moving"

    def waited(seconds: float) -> bool:
        """After a wait for a turn, validate what the base holds now, and leave the wait out of
        the retry budget."""
        nonlocal deadline
        deadline += seconds
        _run(wt, log, "git", "fetch", "-q", "origin")
        moved = not _run(wt, log, "git", "merge-base", "--is-ancestor", f"origin/{base}", "HEAD")
        return moved and rebased()

    while attempt < TRIES or time.monotonic() < deadline:
        if attempt >= TRIES:
            log.write("--- main moved again, waiting to retry\n")
            log.flush()
            time.sleep(PAUSE)
        attempt += 1
        _run(wt, log, "git", "fetch", "-q", "origin")
        try:
            if not rebased() and not _validates(wt, log, after_wait=waited):
                word = "validate-failed"
                break
        except _Stop as stop:
            word = stop.args[0]
            break
        _run(wt, log, "git", "fetch", "-q", "origin")
        if not _run(wt, log, "git", "merge-base", "--is-ancestor", f"origin/{base}", "HEAD"):
            continue
        # land pushes only its own landing branch, which may be the owner's engineBranch
        env = {**os.environ, "ALLOW_BRANCH_PUSH": "1"}
        if _run(wt, log, "git", "push", "origin", f"HEAD:{base}", env=env):
            sha = gitfiles.run(wt, "rev-parse", "--short", "HEAD").stdout.strip()
            pending_step(wt, story, body, log)
            return "pushed", sha
        _run(wt, log, "git", "fetch", "-q", "origin")
        if _run(wt, log, "git", "merge-base", "--is-ancestor", f"origin/{base}", "HEAD"):
            word = "push-failed"  # main did not move, so the push error in the log is the reason
            break
    # the branch's own commits, so a later land does not amend them a second time
    _run(wt, log, "git", "reset", "-q", "--keep", head)
    return word, ""


def _rebased(wt: Path, story: str, body: str, head: str, base: str, told: set[str], log) -> bool:
    """Squash and rebase on the fetched base and check the commit. Raises _Stop on a refusal.
    True when its tree needs no validation: it has a pass on record, or HEAD passed before the
    rebase and nothing the base gained since changes a file of the story, a test that imports one
    or a module such a test imports. That pass is then recorded for the new tree, which the
    pre-push hook reads.
    shortcut: imports are followed one level, by module name, upgrade when a break lands that a
    test reaches through a second module or a path it reads."""
    # the base HEAD passed on, when it did, read before the reset drops that commit
    passed = validated.recorded_pass(gitfiles.out(wt, "rev-parse", "HEAD^{tree}").strip())
    prior = gitfiles.out(wt, "merge-base", "HEAD", f"origin/{base}").strip() if passed else ""
    # an earlier try's LIMITS.json amend would conflict with the one main now holds
    gitfiles.run(wt, "reset", "-q", "--keep", head)
    if not squash(wt, story, log):
        raise _Stop("squash-failed")
    if not _run(wt, log, "git", "rebase", f"origin/{base}"):
        _run(wt, log, "git", "rebase", "--abort")
        _run(wt, log, "git", "reset", "-q", "--keep", head)
        raise _Stop("rebase-conflict")
    area, since = intake.files_area(body), f"origin/{base}"
    # a file outside the Files area is named and still lands: refusing it made every restart
    # repeat the edit, and the reader judges it
    changed = gitfiles.run(wt, "diff", "--name-only", "--no-renames", since, "HEAD").stdout
    outside = [p for p in changed.splitlines() if area and not intake.in_area(p, area)]
    if outside:
        names = ", ".join(outside)
        log.write(f"Note: this commit changes {names}, outside story #{story}'s Files area "
                  f"({', '.join(area)}).\n")
        _story_comment(wt, story, f"This commit changes files outside the Files area: {names}. "
                       f"The Files area is {', '.join(area)}.", told, log)
    refused, gone = land_gate.weakening(wt, since, body)
    for word, check in (("weakened-test", lambda: refused),
                        ("cut-grew", lambda: growth(wt, since, body)),
                        ("unplanned-file", lambda: area and unplanned(wt, since, body)),
                        ("unproven-test", lambda: unproven(wt, since, body))):
        if text := check():
            log.write(text + "\n")
            raise _Stop(word)
    if warned := limits.size_warning(wt, since, body):
        log.write(warned + "\n")
    limits.record_long_functions(wt, since, body)
    if gone:
        names = ", ".join(gone)
        log.write(f"Removed tests that story #{story} names: {names}.\n")
        _story_comment(wt, story, f"This commit removes the tests the story names: {names}.",
                       told, log)
    tree = gitfiles.out(wt, "rev-parse", "HEAD^{tree}").strip()
    if passed := validated.recorded_pass(tree):
        log.write(f"--- tree {tree[:12]} passed validation at {passed['time']}, so land reuses "
                  "that record and does not validate again\n")
        return True
    # only a validate.sh repo has its tests mapped to the files they import
    if not prior or agent_loop.validation_command(wt) != ["bash", "scripts/validate.sh"]:
        return False
    diff = ("diff", "--name-only", "--no-renames")
    # every landing moves the ceiling, so its file would tie any two stories together
    own = set(gitfiles.out(wt, *diff, since, "HEAD").splitlines()) - {limits.LIMITS_FILE}
    gained = set(gitfiles.out(wt, *diff, prior, since).splitlines())
    tests = set(validate_tests(wt, since))
    texts = "\n".join((wt / t).read_text(encoding="utf-8", errors="replace")
                      for t in tests if (wt / t).is_file())
    modules = {Path(p).stem for p in gained if p.endswith(".py")}
    if gained & (own | tests) or any(_imports(texts, {m}) for m in modules):
        return False
    validated.record(wt, tree)
    commits = gitfiles.out(wt, "log", "--format=%h %s", f"{prior}..{since}").splitlines()
    log.write(f"--- {since} gained commits unrelated to this story, so the passed result stands "
              f"and land does not validate again: {'; '.join(commits)}\n")
    return True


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
                before = gitfiles.run(scratch, "rev-parse", "HEAD").stdout.strip()
                if not first or not head or gitfiles.run(scratch, "cherry-pick", f"{first}..{head}").returncode:
                    gitfiles.run(scratch, "cherry-pick", "--abort")
                    print(f"Story #{story} does not stack on the others, so it lands alone.")
                    continue
                # the tree this story's own land will make
                limits.record_long_functions(scratch, before, story_body(wt, story) or "")
                trees.append(gitfiles.run(scratch, "rev-parse", "HEAD^{tree}").stdout.strip())
            if len(trees) < 2:
                return False
            link_venv(main, scratch)
            with agent_loop.holding("landing"):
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
    """Hold the story's lock while the block runs. Yields "" once it is held here, else the pid
    of the land that holds it. The kernel drops a flock when its holder exits, so no lock goes
    stale. A land never removes the file, since two lands could then each lock their own copy."""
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
    root, branch = _main_checkout(wt), agent_loop.default_branch(wt)  # read before cleanup removes the worktree
    for line in cleanup(wt):
        print(line)
    if root is None:
        print("Main checkout not found, so its fast-forward is skipped.")
        return 0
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


def _p0_refusal(issues: list | None) -> str:
    """The refusal naming every open P0 story, or when the open stories could not be read (None), else ""."""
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


def _size_goal(issues: list) -> int | None:
    """The line limit in an open epic's `Size goal: at most N lines`, else None. An epic carries the epic label or a `Work type: Epic` line (#2456)."""
    epics = [i.get("body") or "" for i in issues
             if re.search(r"Work type:\s*Epic\b", i.get("body") or "") or any((l.get("name") if isinstance(l, dict) else l) == "epic" for l in i.get("labels") or [])]
    m = re.search(r"Size goal:\s*at most ([\d,]+) lines", "\n".join(epics))
    return int(m.group(1).replace(",", "")) if m else None


def _size_refusal(wt: Path, issues: list) -> str:
    """The refusal when the audit has not read every changed file or the tracked lines pass the open epic's goal, else a line with both figures."""
    unread = _unread(wt)
    if unread is None:
        return "Refused: the audit ledger could not be read, so nothing was promoted."
    if unread:
        return f"Refused: {unread} files changed since the audit read them, so nothing was promoted. List them: python3 skills/audit/scripts/audit_ledger.py --pending"
    lines, goal = limits.line_totals(wt)[0], _size_goal(issues)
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
    issues = open_issues.fetch(slug) if slug else None  # one read serves the P0 check and the size goal (#2472)
    why = _p0_refusal(issues) or _ci_refusal(slug, head)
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
            audited = _size_refusal(wt, issues)
            print(audited)
            if audited.startswith("Refused"):
                return 1
            rehearsed, said = _rehearse_upgrade(repo, wt, head)
            if not rehearsed:
                print(f"Refused: a main user's update to {staging} fails in a sandbox, so nothing was promoted.\n{said}")
                return 1
            began: list[float] = []  # filled once the run holds its turn, so a wait is not timed (#1714)
            with agent_loop.holding("landing", fresh=True):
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
