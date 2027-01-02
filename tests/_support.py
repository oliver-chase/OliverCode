"""Helpers the tests share: loading a script as a module and building scratch git repos.

Importing this module sets GIT_CONFIG_GLOBAL=/dev/null, GIT_CONFIG_NOSYSTEM=1, a temporary HOME, an empty
repo root and the New York zone for the whole test process (its local config names that root, so no test walks real folders). A machine's global git config (a signing key, a commit template, a `core.hooksPath`,
a different default branch) would otherwise change what a scratch repo does, and a test could pass
or fail because of the machine and not the code.
"""

import atexit
import contextlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
PRETOOL_GUARD = REPO_ROOT / "scripts" / "hooks" / "pretool_guard.py"
ISOLATION = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

# The suite runs with a throwaway HOME, so no test can back up, relink or rewrite the owner's
# real ~/.claude. A test that needs a home of its own still sets one.
REAL_HOME = os.environ.get("HOME")
TEST_HOME = tempfile.mkdtemp(prefix="olivercode-test-home-")
atexit.register(shutil.rmtree, TEST_HOME, ignore_errors=True)
os.environ["HOME"] = TEST_HOME
# uninstall moves the OliverCode home to the Trash, so no test may reach the owner's real one.
os.environ["OLIVERCODE_HOME"] = os.path.join(TEST_HOME, ".olivercode")
# The default timeZone is this computer's zone, so the suite pins New York, as its expected times assume (#1904).
os.environ["TZ"] = "America/New_York"
time.tzset()

# olivercode.local.json lists this machine's real repos, and a command that reaches them
# (sync-hooks, health) would write there. The config names an empty repo root instead, so placement.config()
# and placement.checkouts() read a folder the harness made, whatever folder the checkout sits in (#1435).
TEST_REPO_ROOT = Path(TEST_HOME) / "repos"
TEST_REPO_ROOT.mkdir()
TEST_LOCAL_CONFIG = Path(TEST_HOME) / "olivercode.local.json"
TEST_LOCAL_CONFIG.write_text(json.dumps({"repoRoot": str(TEST_REPO_ROOT), "watchRoots": [str(TEST_REPO_ROOT)]}))
os.environ["OLIVERCODE_LOCAL_CONFIG"] = str(TEST_LOCAL_CONFIG)

os.environ.update(ISOLATION)
# repo_state asks GitHub whether a repo is archived; no test reaches the network, so a test that wants an answer injects one.
os.environ["OLIVERCODE_ARCHIVED"] = "off"

# No test reaches the real gh, claude or osascript (#1271). A guard directory comes first on PATH, and each guard
# names the call on stderr and exits 97. A test that needs one puts its own fake ahead of this directory.
GUARD_STATUS = 97
GUARD_DIR = tempfile.mkdtemp(prefix="olivercode-test-guard-")
atexit.register(shutil.rmtree, GUARD_DIR, ignore_errors=True)
for _tool in ("gh", "claude", "osascript"):
    _guard = Path(GUARD_DIR) / _tool
    _guard.write_text(f'#!/bin/sh\necho "test guard: unexpected call to {_tool} $*; supply a fake or patch it" >&2\nexit {GUARD_STATUS}\n')
    _guard.chmod(0o755)
os.environ["PATH"] = GUARD_DIR + os.pathsep + os.environ.get("PATH", "")

# The one scripts/ path insert: every test imports this module first, so `lib.*` is importable from any test.
sys.path.insert(0, str(REPO_ROOT / "scripts"))

# A sandbox that refuses `ps` fails no test: every reader of the process table goes through process_table._ps, and here a refused
# `ps` reads as an empty table. A test that wants rows patches _ps itself, and where `ps` runs the real table is read.
from lib import model, process_table  # noqa: E402

_real_ps = process_table._ps


def _ps_or_nothing(*args):
    try:
        return _real_ps(*args)
    except PermissionError:
        return ""


process_table._ps = _ps_or_nothing

# The built hooks are untracked (HOOK-OUTPUTS-1), and many tests copy or run them, so a fresh clone
# builds them before any test reads one. The build rewrites only a hook that changed.
subprocess.run([sys.executable, str(REPO_ROOT / "scripts" / "build-hooks.py")], check=True)


def temp_dir(case, prefix="olivercode-test-", resolve=False):
    """A fresh temporary folder that the test case removes when it ends."""
    path = Path(tempfile.mkdtemp(prefix=prefix))
    case.addCleanup(shutil.rmtree, path, ignore_errors=True)
    return path.resolve() if resolve else path


def unseal_git(case):
    """Patch model.sealed to seal nothing, for the span of `case`: a worktree's own git calls are sealed from the owner's sign-ins
    (gitfiles.run, #3686), and a test about something else runs it plain, as it did before that seal existed."""
    case.enterContext(mock.patch.object(model, "sealed", side_effect=lambda command, cwd, env=None: (list(command), dict(env) if env is not None else dict(os.environ))))


FAKE_GH = """#!/bin/sh
case " $FAKE_GH_OFFLINE " in *" $3 "*) echo "error connecting to api.github.com" >&2; exit 1;; esac
case "$FAKE_GH_MODE" in
  offline) echo "error connecting to api.github.com" >&2; exit 1;;
  gone) echo "GraphQL: Could not resolve to a Repository with the name '$3'. (repository)" >&2; exit 1;;
esac
case " $FAKE_GH_ARCHIVED " in *" $3 "*) echo '{"isArchived": true}';; *) echo '{"isArchived": false}';; esac
"""  # the repos named in FAKE_GH_OFFLINE fail as offline, and FAKE_GH_MODE fails every repo, as `offline` or `gone`


def fake_gh_path(case, script: str) -> str:
    """Write a fake `gh` SCRIPT to a scratch bin folder and return the PATH entry that puts it ahead of the real one."""
    bin_dir = temp_dir(case, "olivercode-fakegh-")
    gh = bin_dir / "gh"
    gh.write_text(script)
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
    return f"{bin_dir}{os.pathsep}{os.environ['PATH']}"


def started(test, patch):
    """Start PATCH now and stop it when TEST ends; returns what starting it returns."""
    value = patch.start()
    test.addCleanup(patch.stop)
    return value


def access(args, push=True):
    """The reply to the read of the account's push access (log_action.write_refusal, #1744), or None for any other `gh api` call."""
    if len(args) == 1 and args[0].startswith("repos/") and args[0].count("/") == 2:
        return subprocess.CompletedProcess(args, 0, json.dumps({"permissions": {"push": push}}), "")
    return None


def recorded_writes(home, name="gh-writes.json"):
    """The stamps of the GitHub writes recorded in the OliverCode `home` (gh-writes.json), or [] when none were."""
    path = Path(home) / name
    return json.loads(path.read_text())["t"] if path.exists() else []


def quiet(fn, *args, **kwargs):
    """Run fn with stdout captured; return (result, printed text)."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = fn(*args, **kwargs)
    return result, out.getvalue()


def looked(fn, *args, **kwargs):
    """Run a health check; return ((passed, failed, skipped, warned), its rows as the lines `olivercode health` prints)."""
    from lib.health_report import lines
    rows = fn(*args, **kwargs)
    count = {level: sum(r.level == level for r in rows) for level in ("OK", "FAIL", "SKIP", "WARN")}
    text = "".join(f"  [{'INFO' if level == 'SKIP' else level}] {line}\n" for level, line in lines(rows))
    return tuple(count.values()), text


def health_results(**kwargs):
    """What the launcher passes maintain: cmd_health.health_results, looked up per call so a test can patch it."""
    from lib import cmd_health
    return cmd_health.health_results(**kwargs)


def fake_health(*rows):
    """A stand-in for cmd_health.health_results that returns the given (level, text) rows in one section."""
    from lib.repo_state import Problem
    return lambda **_: [("", [Problem("", text, level=level) for level, text in rows])]


def git_env(**extra):
    """The environment for a git call in a scratch repo.

    Every GIT_ variable is dropped, because a suite that runs inside a hook, `git rebase -x` or
    `git bisect run` inherits GIT_DIR and GIT_INDEX_FILE, which would aim git at this checkout.
    The isolation settings come back after the drop. OLIVERCODE_SCAN_TREE goes too, so a commit
    in a scratch repo checks what it stages, even when `validate.sh --tree` started the suite.
    """
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("GIT_") and k != "OLIVERCODE_SCAN_TREE"}
    env.update(ISOLATION)
    env.update(extra)
    return env


def git(repo, *args, check=True):
    """Run `git -C repo ...` in the isolated environment and return the CompletedProcess."""
    return subprocess.run(["git", "-C", str(repo), *args], env=git_env(), check=check,
                          capture_output=True, text=True)


def commit_paths(repo, message, *paths):
    """Stage PATHS, every file when none is given, and commit them."""
    git(repo, "add", *(paths or ["-A"]))
    git(repo, "commit", "-q", "--no-verify", "-m", message)


def write_files(root, files):
    """Write each path of FILES under ROOT with its text or bytes, making the folders."""
    for rel, body in files.items():
        (Path(root) / rel).parent.mkdir(parents=True, exist_ok=True)
        (Path(root) / rel).write_bytes(body if isinstance(body, bytes) else body.encode())


_PREPARED = {}


def _prepared_repo(bare, branch, identity):
    """An empty repo built once per kind in this process, so a case copies it and runs no git init and no four config writes."""
    key = (bare, branch, identity)
    if key not in _PREPARED:
        _PREPARED[key] = root = Path(tempfile.mkdtemp(prefix="olivercode-prepared-")).resolve()
        atexit.register(shutil.rmtree, root, ignore_errors=True)
        args = ["init", "-q", *(["--bare"] if bare else []), *(["-b", branch] if branch else [])]
        git(root, *args)
        _settle(root, identity)
    return _PREPARED[key]


def _settle(repo, identity):
    """Turn off automatic maintenance, which runs in the background after a commit or push and holds locks that a copy of the repo can meet half-gone, and set a local author when `identity`."""
    git(repo, "config", "maintenance.auto", "false")
    git(repo, "config", "gc.auto", "0")
    if identity:
        git(repo, "config", "user.email", "test@example.invalid")
        git(repo, "config", "user.name", "Test")


def scratch_repo(path, *, bare=False, branch=None, identity=True, files=None):
    """Make a git repo at `path` that no machine setting can change, and return the path.

    identity=True sets a local author, so a test can commit without a global user. `files` maps a path to its text and is
    written and committed at once.
    """
    path = Path(path)
    if (path / ("HEAD" if bare else ".git")).exists():  # a repo already here (a clone): set it up in place, a copy would overwrite its remote
        _settle(path, identity and not bare)
    else:
        shutil.copytree(_prepared_repo(bare, branch, identity and not bare), path, symlinks=True, dirs_exist_ok=True)
    if files:
        write_files(path, files)
        commit_paths(path, "t")
    return path


def linked_worktree(home, branch="story/1"):
    """A main repo at home/"main" with one commit, and a linked worktree for it at home/"work" on BRANCH. Returns (main, work)."""
    main = scratch_repo(Path(home) / "main")
    git(main, "commit", "-q", "--allow-empty", "-m", "x")
    work = Path(home) / "work"
    git(main, "worktree", "add", "-q", "-b", branch, str(work))
    return main, work


def _sealed_inside():
    """True when this run is already inside a sandbox-exec, which cannot run inside itself."""
    return os.environ.get(model.SEALED_ENV) == "1" or sys.platform == "darwin" and subprocess.run(["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "true"], capture_output=True).returncode != 0


class RepoCase(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_dir(self, "olivercode-claudehooks-", resolve=True)
        self.repo = scratch_repo(self.tmp / "repo")

    def gates(self, point_git_at_them: bool):
        (self.repo / ".githooks").mkdir()
        (self.repo / ".githooks" / "pre-commit").write_text("#!/bin/sh\nexit 0\n")
        (self.repo / ".githooks" / "pre-commit").chmod(0o755)
        if point_git_at_them:
            git(self.repo, "config", "core.hooksPath", ".githooks")


def refusing_git(verb, code, stderr):
    """A patch of gitfiles.run that answers VERB with CODE and STDERR and runs every other git call for real."""
    from lib import gitfiles
    real = gitfiles.run

    def run(repo, *args, **kwargs):
        if args[:1] == (verb,):
            return subprocess.CompletedProcess(args, code, stdout="", stderr=stderr)
        return real(repo, *args, **kwargs)

    return mock.patch.object(gitfiles, "run", run)


def tree_bytes(repo, git=False):
    """Every file in the checkout at REPO with its bytes; the files under .git too when GIT is set."""
    return {str(p.relative_to(repo)): p.read_bytes() for p in repo.rglob("*")
            if p.is_file() and (git or ".git" not in p.relative_to(repo).parts)}


def ship_earlier_runner(oc, current, text):
    """Give the fake OliverCode a history holding TEXT as an earlier runner and CURRENT as its copy (#1645)."""
    path = oc / "scripts" / "lib" / "smoke_runner.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    git(oc, "add", "-A"); git(oc, "commit", "-q", "--allow-empty", "-m", "Ship an earlier runner")
    shutil.copy(current, path)
    git(oc, "add", "-A"); git(oc, "commit", "-q", "--allow-empty", "-m", "Ship the runner")


def load_script(relative, name=None):
    """Load a script under the repo root as a module, whether or not it ends in .py."""
    path = REPO_ROOT / relative
    name = name or path.stem.replace("-", "_")
    loader = SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def run_hook(script, payload, env=None, raw=False):
    """Run a hook script with `payload` (a dict, or text when raw) on stdin and return the CompletedProcess."""
    return subprocess.run([sys.executable, str(script)], input=payload if raw else json.dumps(payload),
                          capture_output=True, text=True, env=env if env is not None else os.environ.copy())


def run_guard(payload, env=None):
    """Run the PreToolUse guard on PAYLOAD (a dict) and return the CompletedProcess; each caller reads the output it needs."""
    return run_hook(PRETOOL_GUARD, payload, env)


def run_install(claude, owner=False, **extra_patches):
    """Run `olivercode install` into CLAUDE with the scheduler, launcher, board, repos walkthrough, inherit, fleet-repo and checkout-gates
    steps patched out and no input to read.

    Each extra patch names a cmd_install attribute and its replacement value; `keeps_memory` patches claude_settings. Returns (code, printed text)."""
    from lib import claude_settings, cmd_install
    patches = {"_claude_dir": claude, "owner_terminal": owner, "_schedule_jobs": None, "_launcher": None, "board_step": None,
               "command_repos": None, "_inherit_memory": None, "_work_folder": None, "_retire_fleet_repo": [], **extra_patches}
    with contextlib.ExitStack() as stack:
        for name, value in patches.items():
            target = claude_settings if name == "keeps_memory" else cmd_install
            if value is None:
                stack.enter_context(mock.patch.object(target, name))
            elif isinstance(value, mock.Mock):
                stack.enter_context(mock.patch.object(target, name, value))
            else:
                stack.enter_context(mock.patch.object(target, name, return_value=value))
        stack.enter_context(mock.patch.object(cmd_install._repo_gates, "has_gates", return_value=False))  # the gates step would write this checkout's git config
        stack.enter_context(mock.patch("builtins.input", side_effect=AssertionError("install read input")))
        stack.enter_context(mock.patch("sys.stdin", io.StringIO("")))
        return quiet(cmd_install.command_install, REPO_ROOT)


def run_uninstall(claude, trash):
    """Run `olivercode uninstall` on REPO_ROOT into CLAUDE, the trash at TRASH, with the launcher, jobs and hooks steps patched out. Returns (code, printed text)."""
    from lib import cmd_install
    with mock.patch.object(cmd_install, "_claude_dir", return_value=claude), mock.patch.object(cmd_install, "_trash_dir", return_value=trash), \
            mock.patch.object(cmd_install, "_unset_hooks", return_value=([], False)), mock.patch.object(cmd_install, "_launcher"), \
            mock.patch.object(cmd_install, "remove_jobs", return_value=[]):
        return quiet(cmd_install.command_uninstall, REPO_ROOT)


def gh_auth_answer(code, scopes="'project', 'repo'"):
    """The `gh auth status` result: signed in with SCOPES when CODE is 0, signed out otherwise."""
    stdout = f"account github (keyring)\nToken scopes: {scopes}\n" if code == 0 else ""
    stderr = "not logged in" if code != 0 else ""
    return subprocess.CompletedProcess(["gh", "auth", "status"], code, stdout, stderr)


def clean_compact_env():
    """The environment without the variables that set or turn off Claude Code's auto-compaction."""
    return {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "DISABLE_AUTO_COMPACT", "DISABLE_COMPACT")}


class HomeCase(unittest.TestCase):
    """A test with its own OLIVERCODE_HOME and no headless flag."""

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))})
        patcher.start()
        os.environ.pop("OLIVERCODE_HEADLESS", None)  # restored with the patch when the test ends
        self.addCleanup(patcher.stop)
