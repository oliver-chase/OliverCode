"""Helpers the tests share: loading a script as a module and building scratch git repos.

Importing this module sets GIT_CONFIG_GLOBAL=/dev/null, GIT_CONFIG_NOSYSTEM=1, a temporary HOME, an empty
repo root and the New York zone for the whole test process (its local config names that root, so no test walks real folders). A machine's global git config (a signing key, a commit template, a `core.hooksPath`,
a different default branch) would otherwise change what a scratch repo does, and a test could pass
or fail because of the machine and not the code.
"""

import atexit
import contextlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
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
os.environ["OLIVERCODE_NO_BACKGROUND"] = "1"
os.environ["OLIVERCODE_NO_STARTUP_CHECK"] = "1"  # manager check skips the start-up checklist (#726); its own tests unset this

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

# The built hooks are untracked (HOOK-OUTPUTS-1), and many tests copy or run them, so a fresh clone
# builds them before any test reads one. The build rewrites only a hook that changed.
subprocess.run([sys.executable, str(REPO_ROOT / "scripts" / "build-hooks.py")], check=True)


def temp_dir(case, prefix="olivercode-test-", resolve=False):
    """A fresh temporary folder that the test case removes when it ends."""
    path = Path(tempfile.mkdtemp(prefix=prefix))
    case.addCleanup(shutil.rmtree, path, ignore_errors=True)
    return path.resolve() if resolve else path


def access(args, push=True):
    """The reply to the read of the account's push access (log_action.write_refusal, #1744), or None for any other `gh api` call."""
    if len(args) == 1 and args[0].startswith("repos/") and args[0].count("/") == 2:
        return subprocess.CompletedProcess(args, 0, json.dumps({"permissions": {"push": push}}), "")
    return None


def recorded_writes(home):
    """The stamps of the GitHub writes recorded in the OliverCode `home` (gh-writes.json), or [] when none were."""
    path = Path(home) / "gh-writes.json"
    return json.loads(path.read_text()) if path.exists() else []


def quiet(fn, *args, **kwargs):
    """Run fn with stdout captured; return (result, printed text)."""
    import contextlib
    import io
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = fn(*args, **kwargs)
    return result, out.getvalue()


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


def scratch_repo(path, *, bare=False, branch=None, identity=True):
    """Make a git repo at `path` that no machine setting can change, and return the path.

    identity=True sets a local author, so a test can commit without a global user.
    """
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    args = ["init", "-q"]
    if bare:
        args.append("--bare")
    if branch:
        args += ["-b", branch]
    git(path, *args)
    # Automatic maintenance runs in the background after a commit or push and holds locks that a copy of the repo can meet half-gone.
    git(path, "config", "maintenance.auto", "false")
    git(path, "config", "gc.auto", "0")
    if identity and not bare:
        git(path, "config", "user.email", "test@example.invalid")
        git(path, "config", "user.name", "Test")
    return path


def load_script(relative, name=None):
    """Load a script under the repo root as a module, whether or not it ends in .py.

    scripts/ goes on sys.path first, because the scripts import `lib.*`.
    """
    scripts = str(REPO_ROOT / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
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


def scheduled_runs(home: Path, task: str, tokens: list, first: int = 0, model: str = "claude-sonnet-5-5"):
    """The desktop app's session files (under HOME/sessions) and the transcripts (under HOME/.claude/projects) of runs of scheduled task TASK. Run N, from FIRST,
    starts N hours after 2026-11-20 00:00 UTC. TOKENS gives each run's tokens, None for a run with no transcript."""
    app, projects = home / "sessions" / "a" / "b", home / ".claude" / "projects" / "p"
    app.mkdir(parents=True, exist_ok=True)
    projects.mkdir(parents=True, exist_ok=True)
    for n, used in enumerate(tokens, first):
        at, session = datetime(2026, 11, 20, tzinfo=timezone.utc) + timedelta(hours=n), f"{task}-{n}"
        (app / f"local_{session}.json").write_text(json.dumps({"scheduledTaskId": task, "cliSessionId": session, "createdAt": int(at.timestamp() * 1000),
                                                              "completedTurns": 1}))
        if used is not None:
            reply(projects / f"{session}.jsonl", f"m-{session}", used, model)


def reply(path: Path, message: str, tokens: int, model: str = "claude-sonnet-5-5"):
    """Add one assistant reply of TOKENS input tokens to the transcript at PATH."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "assistant", "timestamp": "2026-11-20T00:00:00Z",
                             "message": {"id": message, "model": model, "usage": {"input_tokens": tokens}}}) + "\n")


def run_install(claude, owner=False, **extra_patches):
    """Run `olivercode install` into CLAUDE with the scheduler, launcher, board and inherit steps patched out and no input to read.

    Each extra patch names a cmd_install attribute and its replacement value; `keeps_memory` patches claude_settings. Returns (code, printed text)."""
    import contextlib
    import io
    from unittest import mock
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    from lib import claude_settings, cmd_install
    patches = {"_claude_dir": claude, "owner_terminal": owner, "_schedule_jobs": None, "_launcher": None, "board_step": None,
               "_inherit_memory": None, **extra_patches}
    with contextlib.ExitStack() as stack:
        for name, value in patches.items():
            target = claude_settings if name == "keeps_memory" else cmd_install
            if value is None:
                stack.enter_context(mock.patch.object(target, name))
            elif isinstance(value, mock.Mock):
                stack.enter_context(mock.patch.object(target, name, value))
            else:
                stack.enter_context(mock.patch.object(target, name, return_value=value))
        stack.enter_context(mock.patch("builtins.input", side_effect=AssertionError("install read input")))
        stack.enter_context(mock.patch("sys.stdin", io.StringIO("")))
        return quiet(cmd_install.command_install, REPO_ROOT)


def clean_compact_env():
    """The environment without the variables that set or turn off Claude Code's auto-compaction."""
    return {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "DISABLE_AUTO_COMPACT", "DISABLE_COMPACT")}


NOW = datetime(2026, 11, 22, 12, tzinfo=timezone.utc)  # noon UTC is still 22 Nov in New York


def stage(story: str, name: str, hhmm: str, seconds: int = 0, repo: str = "r") -> dict:
    return {"story": story, "repo": repo, "stage": name, "at": f"2026-11-22T{hhmm}:00Z", "seconds": seconds}


def queue(ready: list, slug: str = "o/r", hhmm: str = "09:00") -> dict:
    repo = slug.rsplit("/", 1)[-1]
    return {**stage(f"run-{repo}", "queue", hhmm, repo=repo), "slug": slug, "ready": ready}


def issue(created: str, closed: str | None = None, reason: str = "completed") -> dict:
    return {"created_at": created + "T00:00:00Z", "closed_at": closed + "T00:00:00Z" if closed else None, "state_reason": reason if closed else None}


def write_log(home: Path, rows: list[dict], name: str = "run-log.jsonl"):
    path = home / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


@contextlib.contextmanager
def only_this_checkout(oc: Path):
    """Run Popen against this checkout's git only and refuse any socket; yield the Popen mock."""
    real, refuse = subprocess.Popen, AssertionError("the report reached outside this checkout's git")

    def guard(args, *more, **kw):
        if list(args[:3]) != ["git", "-C", str(oc)]:
            raise refuse
        return real(args, *more, **kw)

    with mock.patch("subprocess.Popen", side_effect=guard) as popen, mock.patch("socket.socket", side_effect=refuse):
        yield popen


def digest_text(home: Path) -> str:
    """The digest cmd_status writes under `home`, for one repo with one open story and nothing else."""
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    from lib import cmd_status

    target = home / "digest.md"
    cmd_status.digest("o/r", count=lambda s, state: 1, fetch=lambda s, since: [], now=NOW, out=lambda t: None, runs=lambda: [],
                      target=target, opened=lambda slug: [], waiting=lambda: [])
    return target.read_text(encoding="utf-8")


class HomeCase(unittest.TestCase):
    """A test with its own OLIVERCODE_HOME and no headless flag."""

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))})
        patcher.start()
        os.environ.pop("OLIVERCODE_HEADLESS", None)  # restored with the patch when the test ends
        self.addCleanup(patcher.stop)
