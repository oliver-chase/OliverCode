#!/usr/bin/env python3
"""Claude Code SessionStart hook: tells the session what would silently fail here, in whatever folder it starts.
It prints nothing when nothing is wrong, so a healthy session pays no context for it.
"""

from __future__ import annotations

import json
from collections import Counter
import os
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # for `from lib import ...`
try:  # before any import below that an old Python cannot parse
    from lib.cli import MIN_PYTHON, MIN_PYTHON_TEXT, PYTHON_FIX
except Exception:  # noqa: BLE001 -- the warning below still has to reach the owner
    MIN_PYTHON, MIN_PYTHON_TEXT, PYTHON_FIX = (3, 12), "3.12", "install it and run `olivercode install`"
if sys.version_info[:2] < MIN_PYTHON:
    _text = (f"OliverCode's hooks and guards are off: python3 is {sys.version_info[0]}.{sys.version_info[1]} and they need {MIN_PYTHON_TEXT} or newer. "
             f"No tool call is blocked. Fix: {PYTHON_FIX}, then run `olivercode install`.")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": _text}, "systemMessage": _text}))
    sys.exit(0)
from lib import agent_loop, failure_log, gh_budget, gitfiles, main_checkout, repo_gates, saved_state  # noqa: E402


class Note(str):
    """A note that says whether the owner sees it too, and not only the session."""

    def __new__(cls, text: str, shown: bool = False):
        self = super().__new__(cls, text)
        self.shown = shown
        return self


def notes(cwd: Path, claude_dir: Path) -> list[str]:
    out = []
    try:
        from lib.launchd import RULE_LINKS
        from lib.local_config import OC_ROOT
        from lib.skill_links import link_state
        for name, rel in RULE_LINKS.items():
            if link_state(claude_dir / name, OC_ROOT / rel) == "broken":
                out.append(f"~/.claude/{name} is a broken link, so OliverCode's rules did not load. "
                           "Run `scripts/olivercode install` from the OliverCode folder.")
    except Exception as exc:  # noqa: BLE001 -- never blocks a session
        failed_open("session_check: rule link check", exc)
    out += ([] if failure_log.headless() else  # a builder starts near its token budget, so it skips the placement scan (#911)
            placement_notes()) + job_notes() + python_notes() + gh_notes() + found_notes() + checkout_notes() + install_notes(claude_dir)
    try:
        root = repo_gates.repo_root(cwd)
        if root:
            out += old_changes(root)
            if repo_gates.has_gates(root):
                problem = repo_gates.gate_problem(root)
                if problem:
                    out.append(f"In {root.name}, the gates are not running: {problem}. Commits are refused until it is fixed. "
                               f"Run `{repo_gates.fix_command(root)}`" + ("" if (root / ".git").is_file() else ", or `olivercode sync-hooks` for a fleet repo") + ".")
            else:
                out.append(f"{root.name} has no commit gates of its own (no .githooks/pre-commit), "
                           "so nothing checks a commit here for secrets or broken rules.")
    except Exception as exc:  # noqa: BLE001 -- never blocks a session
        failed_open("session_check: commit gate check", exc)
    return out


def found_notes() -> list[str]:
    """One line naming each finding a build saved, and each other finding open for over 24 hours, until it is closed. A headless builder is told none, since it would report them again as its own."""
    if failure_log.headless():
        return []
    try:
        from lib import cmd_found
        from lib.owner_queue import now
        cutoff = (now() - timedelta(hours=24)).isoformat(timespec="seconds")
        old = [i for i in cmd_found.open_items() if i.get("repo") or i.get("created", "") < cutoff]
    except Exception as exc:  # noqa: BLE001 -- never blocks a session
        failed_open("session_check: findings check", exc)
        return []
    builds = Counter((i["repo"], i["story"]) for i in old if i.get("repo"))
    many = {k for k, c in builds.items() if c > 1}
    out = [f"{builds[k]} findings were saved by a build of {k[0]} #{k[1]}. Read them with `olivercode found list`, file each and close it with `olivercode found done ID --story N` or `--reason \"TEXT\"`." for k in sorted(many)]
    return out + [f"Finding #{i['id']} " + (f"was saved by a build of {i['repo']} #{i['story']}" if i.get("repo") else "has been open over 24 hours") + f": {i['text']}. File a story and run `olivercode found done {i['id']} --story N`, or give a reason with `--reason \"TEXT\"`." for i in old if (i.get("repo"), i.get("story")) not in many]


def old_changes(root: Path) -> list[str]:
    """One line when a main checkout (not a worktree) holds changed files and the oldest edit is over two days old (#2005).
    A deleted file has no edit time, so it is not counted."""
    if not (root / ".git").is_dir():
        return []
    paths = gitfiles.changed_paths(root)
    times = [(root / p).stat().st_mtime for p in paths if (root / p).exists()]
    days = int((time.time() - min(times)) // 86400) if times else 0
    if days < 2:
        return []
    base = f"origin/{agent_loop.default_branch(root)}"
    land = (f"A main checkout takes no commit, so to land them make a worktree with `git -C {root} worktree add -b story/N WORKTREE {base}`, "
            "move the changes there, commit and run `olivercode land WORKTREE STORY`. "
            if main_checkout.is_main_checkout(root) else
            f"To keep them, commit them on a branch off {base} in a worktree made with `git -C {root} worktree add -b story/N WORKTREE {base}`. ")
    return [f"{root.name} holds {len(paths)} uncommitted file(s), the oldest edit {days} days old. " + land +
            f"To discard them, first save a snapshot with `cd {root} && olivercode wip save`, then run "
            f"`git -C {root} reset -q && git -C {root} checkout -- . && git -C {root} clean -fd`, where `reset -q` unstages, "
            "and `clean -fd` deletes untracked files for good. An agent's hook refuses these while work is unsaved, so run them yourself."]


def failed_open(what: str, exc: Exception) -> None:
    """Say on stderr that a check failed open, and keep it in the failure log as a hook crash, which maintain reports (#1731)."""
    print(f"{what} failed open: {type(exc).__name__}: {exc}", file=sys.stderr)
    try:
        failure_log.record("hook-crash", f"{what}: {exc!r}")
    except Exception:  # noqa: BLE001 -- the record is best effort
        pass


def run_notes(cwd: Path) -> list[str]:
    """One line while a run is active in this repo: the story in flight, and that requests are filed as stories and join the queue (#992)."""
    if failure_log.headless():
        return []
    try:
        root = repo_gates.repo_root(cwd)
        if not root:
            return []
        from lib import repo_state, run_lock
        slug = repo_state.origin(root)
        rec = run_lock.active(slug) if slug else {}
    except Exception as exc:  # noqa: BLE001 -- never blocks a session
        failed_open("session_check: run lock check", exc)
        return []
    if not rec:
        return []
    building = ", ".join(f"#{n}" for n in rec.get("building") or [])
    return [f"A run is active in {root.name}, {'building ' + building if building else 'building nothing yet'}. "
            "Start no builder here. A request that changes files is filed as a story and joins the queue."]


def placement_notes() -> list[str]:
    """One note naming the repos, worktrees and backups outside repoRoot, or nothing."""
    try:
        from lib import placement
        stray = placement.findings()
    except Exception as exc:  # noqa: BLE001 -- a placement bug never blocks a session
        failed_open("session_check: placement check", exc)
        return []
    if not stray:
        return []
    names = ", ".join(f"{f.path.name} ({f.kind})" for f in stray[:5]) + (f" and {len(stray) - 5} more" if len(stray) > 5 else "")
    return [f"{len(stray)} repo/worktree/backup item(s) sit outside repoRoot: {names}. "
            "Run `olivercode place` for the fix for each, and `olivercode clean` for merged worktrees."]


def job_notes() -> list[str]:
    """One line per job install schedules that is not loaded, and nothing in a headless builder (#1597)."""
    if failure_log.headless():
        return []
    try:
        from lib.health_machine import job_lines
        return [Note(f"{line}.", shown=True) for line in job_lines()[0]]
    except Exception as exc:  # noqa: BLE001 -- never blocks a session
        failed_open("session_check: scheduled job check", exc)
        return []


def checkout_notes() -> list[str]:
    """Names an OliverCode checkout that holds commits origin/main lacks (#785); runs no git merge, since scheduled maintenance does the fast-forward (#901)."""
    try:
        from lib import main_checkout
        from lib.local_config import OC_ROOT
        ahead = main_checkout.ahead_refusal(OC_ROOT) or main_checkout.stale_refusal(OC_ROOT)  # names the commits an ahead checkout holds, with the command that moves them (#785)
    except Exception as exc:  # noqa: BLE001 -- never blocks a session
        failed_open("session_check: checkout fast-forward", exc)
        return []
    return ([ahead] if ahead else []) + update_notes()


def install_notes(claude_dir: Path, root: Path | None = None) -> list[str]:
    """One line when install last ran on other setup code than this checkout holds (#1824). It reads local files only and never runs install."""
    if failure_log.headless():
        return []
    try:
        from lib import cmd_install
        behind = cmd_install.install_is_behind(claude_dir, root or Path(__file__).resolve().parent.parent.parent)
    except Exception as exc:  # noqa: BLE001 -- never blocks a session
        failed_open("session_check: install check", exc)
        return []
    return [Note("OliverCode changed and install has not run. Run `olivercode update`.", shown=True)] if behind else []


STALE_FETCH_SECONDS = 24 * 60 * 60


def python_notes() -> list[str]:
    """The hooks that failed to load under a newer Python, as notes for the owner. The check reruns only when the installed interpreters or this checkout's HEAD
    changed since the last run, and the last answer is shown until then; a headless builder skips it."""
    if failure_log.headless():
        return []
    try:
        from lib import cli
        from lib.claude_settings import HOOKS_DIR, SCRIPTS
        from lib.local_config import OC_ROOT
        stamp = failure_log.home_path() / "python-check.json"
        key = {"pythons": [os.path.realpath(p) for p in cli.python_paths()], "head": gitfiles.out(OC_ROOT, "rev-parse", "HEAD", timeout=3).strip()}
        try:
            saved = json.loads(stamp.read_text())
        except (OSError, ValueError):
            saved = {}
        if saved.get("key") != key:
            saved = {"key": key, "failures": cli.check_python(HOOKS_DIR, SCRIPTS)}
            failure_log.write_private(stamp, json.dumps(saved))
        failures = saved.get("failures") or []
    except Exception as exc:  # noqa: BLE001 -- never blocks a session
        failed_open("session_check: python check", exc)
        return []
    return [Note("A hook does not load under a newer Python, so hooks stay on an older one: " + "; ".join(failures) + ".", shown=True)] if failures else []


def update_notes(root: Path | None = None) -> list[str]:
    """One line when this checkout trails its upstream branch by its local refs (#1285). It never waits on the network:
    a fetch older than a day starts one detached `git fetch`, tried at most once a day, and the next session sees its result."""
    if failure_log.headless():
        return []
    try:
        root = root or Path(__file__).resolve().parent.parent.parent
        behind = gitfiles.run(root, "rev-list", "--count", "HEAD..@{upstream}", timeout=3)  # fails with no upstream or a detached HEAD
        if behind.returncode or gitfiles.run(root, "status", "--porcelain", "--untracked-files=no", timeout=3).stdout.strip():
            return []
        git_dir = gitfiles.out(root, "rev-parse", "--git-dir", timeout=3).strip()
        if git_dir:
            _fetch_if_stale(root, root / git_dir / "FETCH_HEAD")
        count = int(behind.stdout)
    except Exception as exc:  # noqa: BLE001 -- never blocks a session
        failed_open("session_check: update check", exc)
        return []
    return [Note(f"{count} OliverCode update{' is' if count == 1 else 's are'} available. Run `olivercode update`.", shown=True)] if count > 0 else []


def _fetch_if_stale(root: Path, fetch_head: Path) -> None:
    """Start one background fetch when the last fetch and the last attempt are both over a day old."""
    stamp = saved_state.path("update-fetch-attempt")
    now = time.time()
    for path in (fetch_head, stamp):
        if path.exists() and now - path.stat().st_mtime < STALE_FETCH_SECONDS:
            return
    stamp.touch()
    start_fetch(root)


def start_fetch(root: Path) -> None:
    """Start one `git fetch` that outlives the hook; the hook never waits on it."""
    subprocess.Popen(["git", "-C", str(root), "fetch", "--quiet"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def gh_notes() -> list[str]:
    """A note while the shared GitHub rate-limit hold is on, else nothing."""
    try:
        why = gh_budget.refusal()
    except Exception as exc:  # noqa: BLE001 -- never blocks a session
        failed_open("session_check: rate-limit note", exc)
        return []
    return [why] if why else []


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except json.JSONDecodeError:
        data = {}
    cwd = Path(data.get("cwd") or ".")
    found = notes(cwd, Path.home() / ".claude")
    parts = (["OliverCode session check: " + " ".join(found)] if found else []) + run_notes(cwd)
    if parts:
        print(json.dumps(payload(parts, found)))
    return 0


def payload(parts: list[str], found: list[str]) -> dict:
    """The hook's output: every note goes to the session as context, and the update line and each missing-job line also go to the user as a system message (#1285, #1597)."""
    out: dict = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "\n".join(parts)}}
    shown = [n for n in found if getattr(n, "shown", False)]
    if shown:
        out["systemMessage"] = "\n".join(shown)
    return out


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001 -- a broken check must never stop a session from starting
        failed_open("session_check", exc)
        raise SystemExit(0)
