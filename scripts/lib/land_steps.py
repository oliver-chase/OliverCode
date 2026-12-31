"""The steps of a landing that the drain also runs: a story's worktree, its commits squashed, the tests to run, the story's text and the stack of finished stories."""

from __future__ import annotations

import contextlib
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from lib import agent_loop, backlog_setup, board_api, gitfiles, intake, local_config, maintain, model, repo_gates, standard, validated
from lib.limits import TEST_FILE
from lib.repo_state import main_checkout

PENDING = "After-landing step pending"  # how the line starts that the drain reads from a land's output (#1566)


def imports(text: str, names: set[str]) -> bool:
    """Whether an import statement in the Python source `text` names one of `names`."""
    start = r"^\s*(?:from|import)\b(?:[^(\n]*\([^)]*?|.*?)\b"
    return any(re.search(rf"{start}{re.escape(n)}\b", text, re.M) for n in names)


def other_code(paths) -> bool:
    """Whether a path is a kind the short run cannot judge: any file outside .py, .sh and .md."""
    return any(not p.endswith((".py", ".sh", ".md")) for p in paths if p)


def changed_other_code(wt: Path, base: str) -> bool:
    """Whether the story's diff from `base` holds a file the short run cannot judge."""
    return other_code(gitfiles.run(wt, "-c", "core.quotepath=false", "diff", "--name-only", "-z", "--no-renames", base, "HEAD").stdout.split("\0"))


def validate_tests(wt: Path, base: str) -> list[str]:
    """The test files validation runs alone for a story: the tests/test_*.py files a diff from `base` changes, and those that import a changed .py file; [] so the full validation runs when the repo's validation is not scripts/validate.sh or no test is touched; a run of them records no pass, so the landing still runs the full suite once.
    shortcut: an import is matched by its module name on an import line, upgrade when a test reaches code through a name it does not import."""
    if agent_loop.validation_command(wt) != ["bash", "scripts/validate.sh"]:
        return []
    changed = gitfiles.run(wt, "-c", "core.quotepath=false", "diff", "--name-only", "-z", "--no-renames", base, "HEAD").stdout.split("\0")[:-1]
    names = {Path(p).stem for p in changed if p.endswith(".py")}
    found = []
    for test in sorted(Path(wt, "tests").glob("test_*.py")):
        rel = f"tests/{test.name}"
        text = test.read_text(encoding="utf-8", errors="replace") if names and rel not in changed else ""
        if rel in changed or imports(text, names):
            found.append(rel)
    return found


def link_venv(main: Path, wt: Path) -> bool:
    """Link the main checkout's .venv, node_modules and vendor into a new worktree so validation finds the repo's interpreter and
    dependencies, and the node_modules of each package folder one level down (#2564). Returns True when it linked any. A repo without a folder, or a worktree that already has one, is left alone."""
    linked = False
    nested = sorted(f"{d.name}/node_modules" for d in wt.iterdir() if (d / "package.json").is_file() and (main / d.name / "node_modules").is_dir()) if wt.is_dir() else []
    for name in (".venv", "node_modules", "vendor", *nested):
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
    """The folder the repo's core.hooksPath names, relative to the worktree, when it lies inside the repo and the worktree's branch holds a git hook there, else .githooks.
    shortcut: an untracked hooks folder such as .husky/_ is not copied into a worktree, so .githooks is set, upgrade when a repo generates its hooks."""
    named = Path(gitfiles.run(main, "config", "--type=path", "--get", "core.hooksPath").stdout.strip())
    if named.is_absolute() and named.is_relative_to(main):
        named = named.relative_to(main)
    inside = named.parts and not named.is_absolute() and ".." not in named.parts
    return str(named) if inside and any((wt / named / hook).is_file() for hook in repo_gates.GIT_HOOKS) else ".githooks"


def prepare_worktree(wt: Path, main: Path | None = None) -> list[str]:
    """Make a worktree accept its first commit: hooksPath set for this worktree alone (plain `git config` does not override
    config.worktree) to the folder the repo uses, the hooks built, the virtualenv linked. Returns what failed, each with its words."""
    main, problems = main or main_checkout(wt), []
    if main and main != wt:
        link_venv(main, wt)
    builder = wt / "scripts" / "build-hooks.py"
    if builder.is_file():
        command, env = model.sealed([sys.executable, str(builder)], wt)  # a story's own build script, sealed from the owner's sign-ins (#3686)
        if subprocess.run(command, cwd=wt, capture_output=True, env=env).returncode:
            problems.append("scripts/build-hooks.py failed, so the hooks are not built")
    if gitfiles.run(main_checkout(wt) or wt, "config", "extensions.worktreeConfig", "true").returncode or gitfiles.run(wt, "config", "--worktree", "core.hooksPath", _hooks_folder(main or wt, wt)).returncode:
        problems.append("git would not set core.hooksPath for this worktree")
    return problems


def add_worktree(repo: Path, wt: Path, n: str, base: str = "") -> list[str]:
    """`olivercode worktree add N`: create story/N from base, then prepare it. Returns what failed, empty when it is ready to commit."""
    base = base or f"origin/{agent_loop.default_branch(repo)}"
    wt.parent.mkdir(parents=True, exist_ok=True)
    made = gitfiles.run(repo, "worktree", "add", str(wt), "-b", f"story/{n}", base)
    if made.returncode:
        return [f"the worktree was not created: {(made.stderr or made.stdout).strip()}"]
    return prepare_worktree(wt, repo)


PARTIAL = "Partial work from a stopped builder"  # opens the subject of the commit the drain makes to save a stopped builder's work (#1328)


RESUME_NOTE = ("Earlier partial work is present on branch story/{n}. Run `git status` and `git log` first, check what the earlier session already did, "
               "and continue from it without redoing it.")


MERGE_NOTE = "Merge the landing branch in with `git merge {base}`, resolve the conflicts and commit with (#{n}) in the message."


def resume_worktree(repo: Path, wt: Path, n: str, base: str) -> tuple[list[str], str]:
    """Make story/N's worktree for a builder: a fresh story gets a new branch from base, and an existing branch or worktree (an earlier session stopped) is reused, with its commits and uncommitted changes kept and a clean rebase onto base.
    Returns (problems, note for the builder's brief), the note empty for a fresh story."""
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
    if gitfiles.rebase(wt, base, "--autostash").returncode:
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


def squash(wt: Path, story: str, log) -> bool:
    """Replace a branch's commits since it left origin/main, or last merged it, with one commit holding the same tree, so main gains one commit per story and a conflict a merge commit resolved stays resolved through the rebase.
    Its message keeps the first non-merge commit's subject ending in (#N), the form placement's landing_sha reads, and passes over saved partial work so a finished branch never reads as unfinished; returns False when the squash failed."""
    upstream = f"origin/{agent_loop.default_branch(wt)}"
    log_out = gitfiles.run(wt, "log", "--reverse", "--format=%p%x1f%s%x1f%b%x1e", f"{upstream}..HEAD").stdout
    commits = [r.strip("\n").split("\x1f") for r in log_out.split("\x1e") if r.strip()]
    if not commits or len(commits) == 1 and commits[0][1].endswith(f"(#{story})"):
        return True
    kept = [(s, b.strip()) for parents, s, b in commits if " " not in parents and not s.startswith(PARTIAL)]  # two parents make a merge
    own = next((s for s, _ in kept if s.endswith(f"(#{story})")), kept[0][0] if kept else "")  # a range reaching past a history rewrite holds other stories' commits (#2580)
    title = re.sub(r"\s*\(#\d+\)\s*$", "", own).strip() or f"Story {story}"
    tree = gitfiles.run(wt, "rev-parse", "HEAD^{tree}").stdout.strip()
    fork = gitfiles.run(wt, "merge-base", upstream, "HEAD").stdout.strip()
    body = "\n\n".join(f"{'' if s == own else s + chr(10)}{b}".strip() for s, b in kept if s != own or b)
    made = gitfiles.run(wt, "commit-tree", tree, "-p", fork, "-m", f"{title} (#{story})", *(["-m", body] if body else []))
    new = made.stdout.strip()
    if made.returncode or not new or gitfiles.run(wt, "reset", "--soft", new).returncode:
        log.write(f"--- squash failed: {made.stderr.strip()}\n")
        return False
    log.write(f"--- squashed {len(commits)} commits into {new[:8]}\n")
    return True


def story_slug(wt: Path) -> str:
    """owner/name of the repo the story lives in: the origin remote names it, so a fork's inherited config does not. "" when none is found."""
    main = main_checkout(wt) or wt
    try:
        origin = backlog_setup.origin_owner_name(main)
        if origin:
            return f"{origin[0]}/{origin[1]}"
        cfg = local_config.backlog_config(main)
        return f"{cfg['repoOwner']}/{cfg['repoName']}"
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def gh(*args: str) -> str | None:
    """The output of one `gh api` REST call, which spends no GraphQL points. None when it fails. A write is recorded, never refused."""
    try:
        done = board_api.gh_api(list(args))
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None


def story_body(wt: Path, story: str) -> str | None:
    """The story's body, or None when it cannot be read."""
    slug = story_slug(wt)
    return gh(f"repos/{slug}/issues/{story}", "--jq", '.body // ""') if slug else None


ASSET = {".woff", ".woff2", ".ttf", ".otf", ".eot", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico"}  # a binary font or raster image needs no Creates line; an svg is text and does


def unplanned(wt: Path, since: str, body: str) -> str:
    """The refusal of a commit that adds a file no Creates line names, or "". A test file, any file under test, tests or __tests__, and a binary font or raster image need no Creates line."""
    planned = intake.creates(body)
    added = [p for p in gitfiles.run(wt, "diff", "--find-renames", "-z", "--name-only", "--diff-filter=A", since, "HEAD").stdout.split("\0") if p]  # -z: git quotes an accented name otherwise, and it would never match its Creates line
    binary = {p for line in gitfiles.run(wt, "diff", "-z", "--numstat", "--diff-filter=A", since, "HEAD").stdout.split("\0") if line.startswith("-\t-\t") for p in [line[4:]]}
    extra = [p for p in added if p not in planned and not (p in binary and Path(p).suffix.lower() in ASSET) and p != standard.MAP_FILE and not (TEST_FILE.search(Path(p).name) or {"test", "tests", "__tests__"} & set(Path(p).parts[:-1]))]  # the name only: a bare spec folder also holds product documents
    return (f"Refused: this commit adds {', '.join(extra)}, {standard.UNPLANNED}, so nothing landed. "
            "Put the code in an existing file, or add a Creates line with its Fit reason.") if extra else ""


BOX_FOLDER = re.compile(r"(?:^|/)boxes/")  # a measured screen, recorded against a drawing
EXPECTED_FOLDER = re.compile(r"(?:^|/)(?:golden|baselines|snapshots)/")
DRAWING_FOLDER = re.compile(r"(?:^|/)mockups?/")


def expected_result(path: str) -> bool:
    """Whether `path` is a build's expected result: a measured box file, a `.snap` file, or one under a golden, baselines or snapshots folder."""
    return bool(BOX_FOLDER.search(path) or EXPECTED_FOLDER.search(path) or path.endswith(".snap"))


def drawing(path: str) -> bool:
    """Whether `path` is a drawing, under a mockup or mockups folder, a box file is measured from."""
    return bool(DRAWING_FOLDER.search(path))


def rewrote_expected(wt: Path, since: str, area: list[str]) -> str:
    """The refusal of a commit that changes an existing expected-result file `area` does not grant, or "". A box file is granted when `area`
    names and the commit also changes the drawing it is measured from, and a box file is held only in a repo that tracks a mockup or mockups folder; any other expected file needs its own name in `area`."""
    changed = [p for p in gitfiles.run(wt, "diff", "--find-renames", "-z", "--name-only", "--diff-filter=M", since, "HEAD").stdout.split("\0") if p]
    redrawn = {p for p in changed if drawing(p)} & set(area)
    drawn = any(drawing(p) for p in gitfiles.run(wt, "ls-files", "-z").stdout.split("\0"))  # a repo with no mockups has no drawing a box file is measured from
    extra = [p for p in changed if expected_result(p) and p not in area and (drawn or not BOX_FOLDER.search(p)) and not (BOX_FOLDER.search(p) and redrawn)]
    return (f"Refused: this commit changes {', '.join(extra)}, an expected file the Files area does not name, so nothing landed. "
            "Name the file on the Files area, or name and change the mockup it is measured from.") if extra else ""


GUIDE_PATH = re.compile(r"(?:^|/)docs/.+\.md$|(?:^|/)(?:README|CHANGELOG)(?:\.md)?$", re.I)  # a shrink story is measured on its code and tests, or on these when it changes nothing else


def grew(wt: Path, base: str, title: str, body: str) -> str:
    """The refusal of a shrink story whose commits leave code and test lines the same or higher, or "" (#2861). A change to guides
    alone is measured on the guides."""
    if not intake.shrinks(title, body):
        return ""
    rows = [r.split("\t") for r in gitfiles.run(wt, "diff", "--numstat", "--no-renames", f"origin/{base}...HEAD").stdout.splitlines()]
    rows = [r for r in rows if r[0] != "-"]
    counted = [r for r in rows if not GUIDE_PATH.search(r[2])] or rows
    added, removed = (sum(int(r[i]) for r in counted) for i in (0, 1))
    return "" if removed > added else (f"Refused: {standard.GREW}, and its commits add {added} code and test lines "
                                       f"and remove {removed}, so nothing landed.")


def stack(items: list[tuple[Path, str]]) -> bool:
    """Stack the commits of several finished stories on the landing branch in a scratch worktree, run the repo's quick validation once, and record that pass for the tree after each story so each story's own land validates nothing again; a story whose commits conflict with the stack lands alone, and nothing is recorded when the stack fails.
    shortcut: a pass is recorded for each intermediate tree without running it, since the tip's pass covers them; upgrade when the landing branch must pass at every commit."""
    main, base = main_checkout(items[0][0]), agent_loop.default_branch(items[0][0])
    if not main:
        return False
    with tempfile.TemporaryDirectory(prefix="land-stack-") as tmp:
        scratch = Path(tmp).resolve()  # a check that compares its own path with the one it was started by runs nothing through a linked folder (macOS /var)
        gitfiles.run(main, "fetch", "-q", "origin")
        with gitfiles.temp_worktree(main, f"origin/{base}", scratch) as made:
            if not made:
                return False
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
            with agent_loop.holding("landing"):
                passed, tail = agent_loop.validate(scratch)
            print(f"A batch of {len(trees)} stories {'passed' if passed else 'failed'} its one validation." + ("" if passed else f"\n{tail}"))
            if passed:
                for tree in trees[:-1]:
                    validated.record(scratch, tree)
            return passed
