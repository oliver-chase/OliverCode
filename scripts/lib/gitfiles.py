"""The git helper the modules that run git share (#1457), and the reader of `git ls-files` for the checks that list a repo's files."""
from __future__ import annotations

import contextlib
import shlex
import shutil
import subprocess
import sys
from pathlib import Path


WORKTREES_FOLDER = "_worktrees.noindex"  # repo_state.WORKTREES: duplicated here so this leaf module needs no import of it (#3686)


def sealed_repo(repo: Path) -> bool:
    """True unless REPO's .git is a real directory outside the worktrees folder. A linked story worktree always has a .git file (a pointer a
    builder could rewrite), so it is sealed; a plain repo nested inside the worktrees folder is sealed too, in case one was turned into a real
    git dir in place. Anything else, a checkout the builder never reaches, is trusted and runs unsealed (#3686)."""
    git = Path(repo) / ".git"
    if not git.is_dir():
        return True
    try:
        resolved = git.resolve()
    except OSError:
        return True
    return WORKTREES_FOLDER in resolved.parts


def run(repo: Path, *args: str, timeout: float | None = None, env: dict | None = None, text: bool = True) -> subprocess.CompletedProcess:
    """`git -C REPO ARGS` with its output captured. A timeout or a missing git is returncode 124 with the reason in stderr, so one slow repo is a failed row
    and never a crash of the whole run. text=False returns bytes.
    A sealed repo (sealed_repo) runs under model.sealed, so a hook, filter, fsmonitor command or build script it runs sees no owner sign-in, and any
    commit it makes is unsigned (commit.gpgsign=false); a network call (fetch, push, pull, ls-remote) needing the owner's own sign-in must be pointed
    at a checked main checkout instead, since this run adds no allow list and a gate that needs a sign-in may fail here."""
    try:
        command = ["git", "-C", str(repo), *args]
        if sealed_repo(Path(repo)):
            from lib import model  # local: model imports local_config, which imports this module (#3686)
            command, env = model.sealed(["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args], repo, env)
        return subprocess.run(command, capture_output=True, timeout=timeout, env=env,
                              **({"text": True, "errors": "replace"} if text else {}))
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(["git", *args], 124, "" if text else b"", f"git {args[0] if args else ''} did not finish: {exc}" if text else b"")


def out(repo: Path, *args: str, timeout: float | None = None, env: dict | None = None, check: bool = False) -> str:
    """The stdout of `git -C REPO ARGS` with its trailing newline kept, or '' when git fails. check=True raises CalledProcessError on a failure."""
    done = run(repo, *args, timeout=timeout, env=env)
    if check and done.returncode:
        raise subprocess.CalledProcessError(done.returncode, done.args, done.stdout, done.stderr)
    return done.stdout if done.returncode == 0 else ""


def rebase(wt: Path, base: str, *flags: str) -> subprocess.CompletedProcess:
    """`git rebase FLAGS BASE` in WT. A failed rebase is aborted before it returns, so the worktree is never left mid-rebase.
    Two edits to different sentences of one docs/SYSTEM-MAP.md row both land, through merge_map.py."""
    driver = Path(__file__).with_name("merge_map.py")
    done = run(wt, "-c", f"core.attributesFile={driver.with_suffix('.attributes')}",
               "-c", f"merge.map.driver={shlex.quote(sys.executable)} {shlex.quote(str(driver))} %A %O %B", "rebase", *flags, base)
    if done.returncode:
        run(wt, "rebase", "--abort")
    return done


@contextlib.contextmanager
def temp_worktree(repo: Path, rev: str, path: Path, timeout: float | None = None):
    """Make a detached worktree of REV at PATH, yield whether git made it, and delete it and its folder on exit only when it did."""
    made = run(repo, "worktree", "add", "--detach", "-f", str(path), rev, timeout=timeout).returncode == 0
    try:
        yield made
    finally:
        if made:  # a failed add leaves a path someone else may hold, so nothing is removed
            run(repo, "worktree", "remove", "--force", str(path), timeout=timeout)
            shutil.rmtree(path, ignore_errors=True)


def tracked_files(repo_root: Path, *args: str) -> list[str]:
    """The paths `git ls-files ARGS` prints for the repo, or an empty list when git fails. -z keeps each name unquoted (#1885)."""
    return [f for f in out(repo_root, "-c", "core.quotepath=false", "ls-files", "-z", *args).split("\0") if f]


def changed_paths(repo: Path, *paths: str) -> list[str]:
    """Every path git status shows as modified, staged, deleted or untracked, limited to PATHS when given.
    With -z a rename or copy entry is followed by its old name as a field of its own, which is skipped (#1885)."""
    fields = out(repo, "status", "--porcelain", "-z", "--untracked-files=all", *(["--", *paths] if paths else [])).split("\0")
    names, old_name = [], False
    for field in fields:
        if not old_name and len(field) > 3:
            names.append(field[3:])
        old_name = not old_name and ("R" in field[:2] or "C" in field[:2])
    return names


def shipped(oc_root: Path, source: str, copy: Path) -> bool:
    """True when COPY is byte for byte a version an OliverCode commit held at SOURCE, so nobody edited it. A history git cannot read holds none."""
    blob = out(oc_root, "hash-object", "--no-filters", str(copy.resolve()), timeout=60).strip()
    return bool(blob) and blob in out(oc_root, "log", "--format=", "--raw", "--no-abbrev", "--", source, timeout=60).split()


def story_ref(story: str) -> str:
    """The story as the commit-msg gate reads it: a bare number becomes #N, and #N or owner/repo#N is written as given (#1820)."""
    return f"#{story}" if story.isdigit() else story


def commit_changes(repo: Path, paths: list[str], message: str) -> str:
    """The one commit helper for adoption commands (#775): commit PATHS with MESSAGE in one commit and say what happened.
    Never pushes and never skips the repo's own hooks: a refusal is reported and the paths are unstaged."""
    if run(repo, "rev-parse", "-q", "--verify", "HEAD").returncode != 0:
        return "not committed, the repo has no commits"
    if not paths:
        return "nothing to commit"
    present = [p for p in paths if (repo / p).exists()]  # a deleted path is committed by name below
    added = run(repo, "add", "-A", "--", *present) if present else subprocess.CompletedProcess([], 0, "", "")
    done = added if added.returncode else run(repo, "commit", "-q", "-m", message, "--", *paths)
    if done.returncode:
        run(repo, "reset", "-q", "--", *paths)
        lines = (done.stderr or done.stdout).strip().splitlines()
        why = "git add failed" if added.returncode else "the repo's own gates refused it"
        return f"not committed, {why}" + (f" ({lines[0].strip()})" if lines else "")
    return f"committed {run(repo, 'rev-parse', '--short', 'HEAD').stdout.strip()}"


def commit_after(repo: Path, change, subject: str, body: str) -> str:
    """Run CHANGE (a callable that edits files in REPO) and commit every file it changed in one commit.
    A repo with any local change is skipped before CHANGE runs."""
    has_head = run(repo, "rev-parse", "-q", "--verify", "HEAD").returncode == 0
    if clash := (sorted(changed_paths(repo)) if has_head else []):
        return f"not committed, {', '.join(clash[:3])}{' and more' if len(clash) > 3 else ''} already had uncommitted changes"
    change()
    message = f"{subject}\n\n{body}\n\nSize: XS\n"
    return commit_changes(repo, changed_paths(repo), message)


def origin_of(path: str | Path) -> str:
    """'owner/name' of a checkout's origin remote, lower-cased, or '' when it has none."""
    from lib import repo_state  # local: repo_state imports this module
    return (repo_state.origin(path, timeout=30, any_host=True) or "").lower()  # 30s: a timeout here fails open on is_engine_repo's engineBranch check


def is_engine_repo(path: str | Path) -> bool:
    """True when `path` is any checkout of the repository OliverCode runs from."""
    from lib.local_config import OC_ROOT  # local: local_config imports this module
    found = origin_of(path)
    return bool(found) and found == origin_of(OC_ROOT)


# what users run, apart from default_branch, which is where stories land
# shortcut: releases target main by name; upgrade when a repo releases to another branch
RELEASE_BRANCH = "main"


def default_branch(cwd: str | Path) -> str:
    """The branch a story starts from and lands on: the owner's engineBranch for an OliverCode checkout, else origin/HEAD, else the first of
    main, master and develop that origin holds, else main."""
    from lib.local_config import setting  # local: local_config imports this module
    if (engine := setting("engineBranch")) and is_engine_repo(cwd):
        return engine
    try:
        ran = subprocess.run(["git", "-C", str(cwd), "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], capture_output=True, text=True, timeout=30)
        if ran.returncode == 0 and ran.stdout.strip():
            return ran.stdout.strip().removeprefix("origin/")
        for name in ("main", "master", "develop"):
            if subprocess.run(["git", "-C", str(cwd), "rev-parse", "--verify", "-q", f"refs/remotes/origin/{name}"], capture_output=True, timeout=30).returncode == 0:
                return name
    except (OSError, subprocess.SubprocessError):
        pass
    return "main"


LOCAL_BRANCH = "olivercode-local"


def free_branch(root: Path) -> str:
    """The first olivercode-local branch name this checkout does not use yet."""
    name, n = LOCAL_BRANCH, 1
    while run(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}").returncode == 0:
        n += 1
        name = f"{LOCAL_BRANCH}-{n}"
    return name


def upstream(root: Path) -> str:
    """The branch this checkout tracks, or origin/main when none is set (#1032)."""
    out = run(root, "rev-parse", "--abbrev-ref", "@{u}")
    return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else "origin/main"


def commits(root: Path, *revs: str) -> list[str]:
    """One line per commit `git log REVS` lists, as `SHA AUTHOR: subject`. Empty when git refuses."""
    out = run(root, "log", "--format=%h %an: %s", *revs)
    return [line for line in out.stdout.splitlines() if line.strip()] if out.returncode == 0 else []


def ahead_commits(root: Path) -> list[str]:
    """The commits this checkout holds that its upstream lacks. Empty when there are none or no upstream is known (#785, #1032)."""
    return commits(root, f"{upstream(root)}..HEAD")


def ahead_fix(root: Path) -> str:
    """The one command that moves this checkout's local commits to a branch and leaves it level with its upstream. It needs no write access to origin (#785)."""
    q = shlex.quote(str(root))
    return f"git -C {q} branch {free_branch(root)} && git -C {q} reset --keep {upstream(root)}"


def is_worktree(path: Path) -> bool:
    """A linked worktree has a `.git` file that points into the owner's .git/worktrees."""
    git = path / ".git"
    if not git.is_file():
        return False
    try:
        return "/worktrees/" in git.read_text(errors="ignore")
    except OSError:
        return False
