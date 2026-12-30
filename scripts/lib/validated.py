"""The record of passing validations, and the pre-push check that reads it: a passing `scripts/validate.sh` run writes one line to $OLIVERCODE_HOME/validated.jsonl (default ~/.olivercode) with the tree it validated, the time and exit 0.
The pre-push hook refuses a push to main whose commit has no such line younger than seven days."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from lib import failure_log, gitfiles, saved_state

KEEP_LINES = 200
MAX_AGE = timedelta(days=7)
KEPT_BASE_AGE = timedelta(minutes=15)
BASE_PASS_AGE = timedelta(hours=1)
OVERRIDE = "OLIVERCODE_ALLOW_UNVALIDATED_PUSH"
STAMP = "%Y-%m-%dT%H:%M:%SZ"


def path() -> Path:
    return saved_state.path("validated.jsonl")


def working_tree(root: Path) -> str:
    """The tree a commit of everything in the working tree (new files included, ignored files left out) would hold."""
    with tempfile.TemporaryDirectory(prefix="validated-index-") as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        gitfiles.out(root, "add", "-A", env=env, check=True)
        return gitfiles.out(root, "write-tree", env=env, check=True).strip()


def record(root: Path, tree: str | None = None, output: str = "", base: bool = False) -> None:
    """Append one pass for `tree` (the working tree of `root` when none is given), keep the newest 200 lines, and write this checkout's launcher path to $OLIVERCODE_HOME/launcher, which core/hooks/pre-push.sh reads. A non-empty `output` is kept in the row for a reader that reuses the pass, and `base` marks a pass of the default branch's own check."""
    row = {"tree": tree or working_tree(root), "time": datetime.now(timezone.utc).strftime(STAMP), "exit": 0, **({"output": output} if output else {}), **({"base": True} if base else {})}
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    failure_log.write_private(saved_state.path("launcher"), str(Path(__file__).resolve().parent.parent / "olivercode") + "\n")
    with failure_log.locked(target):  # held across the append and the trim, so two drains that record at once keep both rows
        saved_state.append(target, row)
        lines = target.read_text(encoding="utf-8").splitlines()
        if len(lines) > KEEP_LINES:
            failure_log.write_private(target, "\n".join(lines[-KEEP_LINES:]) + "\n")


def has_writer(root: Path) -> bool:
    script = root / "scripts" / "validate.sh"
    try:
        return "validated record" in script.read_text(encoding="utf-8")
    except OSError:
        return False


def recorded_pass(tree: str, age: timedelta = MAX_AGE, base: bool = False) -> dict | None:
    """The newest recent passing record for `tree` (its time and tree), or None when there is none; `base` reads only passes marked as a base check's."""
    now = datetime.now(timezone.utc)
    try:
        lines = path().read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            row = json.loads(line)
            when = datetime.strptime(row["time"], STAMP).replace(tzinfo=timezone.utc)
        except (ValueError, KeyError, TypeError):
            continue
        if row.get("tree") == tree and row.get("exit") == 0 and now - when < age and (row.get("base") or not base):
            return row
    return None


def is_validated(tree: str) -> bool:
    return recorded_pass(tree) is not None


def only_drain_landings(root: Path, ref: str, slug: str, gh) -> bool:
    """True when every commit on `ref` since one whose tree passed under 15 minutes ago closed its story through a drain's landing; GitHub holds that close, so any computer's landing counts.
    shortcut: only the newest 50 commits are read, raise it when more land within 15 minutes."""
    from lib import claims  # late, as is the next: both import agent_loop, which imports this
    import complete_story
    since = []
    log = gitfiles.out(root, "log", "--first-parent", "-n", "50", "--format=%H %T %s", ref)
    for line in log.splitlines():
        sha, tree, subject = line.split(" ", 2)
        if recorded_pass(tree, KEPT_BASE_AGE):
            break
        since.append((sha, re.findall(r"\(#(\d+)\)", subject)))
    else:
        return False
    closed = set()  # an older commit of a story whose newest one passed went in the same landing
    for sha, stories in since:
        if not stories:
            return False
        if stories[-1] in closed:
            continue
        notes = claims.own_comments(gh, slug, int(stories[-1]))[0]
        logged = complete_story.builder_commits([n["body"] for n in notes])
        # a close of a commit found already on the branch landed nothing
        landed = [n for n in notes if n["body"].startswith("Landed by ")
                  and "Run output:\nalready on the " not in n["body"]]
        if not (any(map(sha.startswith, logged)) and complete_story.closed_by_script(landed)):
            return False
        closed.add(stories[-1])
    return True


def check(root: Path, sha: str) -> int:
    """0 when the commit's tree has a recent passing record, the repo has no writer or the override is set; else 1."""
    if not has_writer(root):
        print("  Validation record check skipped (this repo's scripts/validate.sh does not write one).")
        return 0
    try:
        tree = gitfiles.out(root, "rev-parse", f"{sha}^{{tree}}", check=True).strip()
    except subprocess.CalledProcessError:
        print(f"  Validation record check skipped ({sha[:12]} is not a commit in this repo).")
        return 0
    if is_validated(tree):
        return 0
    if os.environ.get(OVERRIDE) == "1":
        print(f"{OVERRIDE}=1: pushing {sha[:12]} to main without a passing validation on record.", file=sys.stderr)
        failure_log.record("pre-push", f"unvalidated push allowed for {sha[:12]}", root.name)
        return 0
    branch = gitfiles.out(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").strip().removeprefix("origin/") or "main"
    print(f"  BLOCKED: tree {tree[:12]} of {sha[:12]}, pushed to the default branch {branch}, has no passing validation from the last 7 days (a local run may run only the touched tests, and CI runs every test).")
    print("  Run `bash scripts/validate.sh` in this checkout with the commit checked out and let it finish with exit 0, then push again.")
    print(f"  To push anyway: {OVERRIDE}=1 git push ...")
    return 1


def _merge_base(root: Path) -> str:  # the merge base of HEAD and the story's start branch on origin, or '' when there is none
    return gitfiles.out(root, "merge-base", "HEAD", f"refs/remotes/origin/{gitfiles.default_branch(root)}").strip()


def scan_base(root: Path) -> str:
    """The merge base of a story branch and its start branch if that tree passed, else ''."""
    if not gitfiles.out(root, "branch", "--show-current").strip().startswith("story/"):
        return ""
    base = _merge_base(root)
    tree = gitfiles.out(root, "rev-parse", f"{base}^{{tree}}").strip() if base else ""
    return base if tree and is_validated(tree) else ""


# a change to one of these, or an added line that deletes or handles a secret, runs every test
RISKY_PATH = re.compile(r"secret|auth|money|promote|install|hooks|gates|validat|smoke_runner|land|"
                        r"placement|maintain|sweep|\.(sh|json|ya?ml)$", re.I)
_RISKY_CONTENT = r"(rmtree|unlink|rmdir|--force|reset\W+--hard|\"-[dD]\"|worktree\W+remove|secret|password|api_?key)"
RISKY_LINE = re.compile(rf"^\+(?!\+\+).*{_RISKY_CONTENT}", re.M | re.I)
RISKY_UNTRACKED_LINE = re.compile(_RISKY_CONTENT, re.I)  # untracked content has no diff "+" to anchor on


def touching(root: Path) -> list[str] | None:
    """The test files that name what this branch changes, or None when every test must run: the change is risky, removes a file, or holds code no test names.
    A document no test names adds none."""
    if not (base := _merge_base(root)):
        return None
    rows = [row.split("\t", 1) for row in
            gitfiles.out(root, "diff", "--no-renames", "--name-status", base).splitlines()]
    untracked = gitfiles.out(root, "ls-files", "--others", "--exclude-standard").splitlines()
    rows += [("A", p) for p in untracked]
    if (not rows or any(state == "D" or RISKY_PATH.search(p) for state, p in rows)
            or RISKY_LINE.search(gitfiles.out(root, "diff", base))
            or any(RISKY_UNTRACKED_LINE.search((root / p).read_text(encoding="utf-8", errors="replace"))
                   for p in untracked)):
        return None
    tests = {p: (root / p).read_text(encoding="utf-8", errors="replace") for p in gitfiles.out(
        root, "ls-files", "tests/test_*.py", "skills/*/scripts/test_*.py").splitlines()}
    picked: set[str] = set()
    for _, path in rows:
        word = re.compile(rf"\b{re.escape(Path(path).stem)}\b")
        named = {t for t, text in tests.items() if word.search(text)}
        covering = {path} if path in tests else named
        if not covering and not path.endswith(".md"):
            return None
        picked |= covering
    return sorted(picked)


def command(argv: list[str]) -> int:
    """`olivercode validated snapshot | record [TREE] | scan-base | touching` (in the current
    repo) or `olivercode validated check SHA`."""
    root = Path(gitfiles.out(Path.cwd(), "rev-parse", "--show-toplevel", check=True).strip())
    if argv == ["snapshot"]:
        print(working_tree(root))
        return 0
    if argv[:1] == ["record"] and len(argv) <= 2:
        record(root, argv[1] if len(argv) == 2 else None)
        return 0
    if argv == ["touching"]:
        picked = touching(root)
        print("full" if picked is None else "\n".join(picked) or "none")
        return 0
    if argv == ["scan-base"]:
        print(scan_base(root))
        return 0
    if len(argv) == 2 and argv[0] == "check":
        return check(root, argv[1])
    print("Usage: olivercode validated snapshot | record [TREE] | scan-base | touching | check SHA")
    return 1
