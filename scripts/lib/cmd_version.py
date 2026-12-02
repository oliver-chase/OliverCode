"""Launcher commands `version-cut` and `docs-check`: thin wrappers over the managed scripts in core/templates/project/scripts/.

OliverCode runs the same files it ships to fleet repos, so the cut and the docs check cannot drift from the managed copies.
"""

from __future__ import annotations

import contextlib
import importlib.util
import subprocess
from datetime import date

from lib import cmd_land, denials, launchd
from lib.cli import flags
from lib.local_config import OC_ROOT
from lib.placement import config as placement_config

LABEL = "com.olivercode.version-cut"
USAGE = "Usage: olivercode version cut | version-cut --story REF [--day YYYY-MM-DD] [--commit, accepted and ignored] | version-cut --schedule --story REF | version-cut --unschedule"
TEMPLATE_SCRIPTS = OC_ROOT / "core" / "templates" / "project" / "scripts"


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, TEMPLATE_SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def schedule(on: bool, story: str = "") -> int:
    return launchd.schedule(on, LABEL, lambda: launchd.job(LABEL, ["version-cut", "--commit", "--story", story], "version-cut.out", StartCalendarInterval={"Hour": 23, "Minute": 50}),
                            "version cut job", "`olivercode version-cut --commit --story STORY` runs daily at 23:50. Remove it with `olivercode version-cut --unschedule`.")


def command_version_cut(argv: list[str]) -> int:
    parsed = flags(argv, {"--day", "--story"}, {"--commit", "--schedule", "--unschedule"})
    if parsed is None or parsed[1]:
        return print(USAGE) or 1
    opts = {"--day": date.today().isoformat(), "--story": "", **parsed[0]}
    scheduling = [a for a in argv if a in ("--schedule", "--unschedule")]
    if len(scheduling) > 1 or (scheduling and scheduling[0] == "--unschedule" and opts["--story"]):
        return print(USAGE) or 1
    if scheduling == ["--unschedule"]:
        return schedule(False)
    if not opts["--story"]:
        return print("version-cut: pass --story REF, the story this cut is filed under.") or 1
    if scheduling:
        return schedule(True, opts["--story"])
    return cut_and_land(load("version_cut"), opts["--day"], opts["--story"])


def cut_and_land(cutter, day: str, story: str) -> int:
    """The cut holds the cut lock, so a land waits until it ends and a second cut refuses (#789)."""
    directory = cmd_land.log_dir()
    directory.mkdir(parents=True, exist_ok=True)
    lock = directory / cmd_land.CUT_LOCK
    with cmd_land._claim(lock) as running:  # a flock, so two cuts never both start
        if running:
            return print("version-cut: a cut is already running.") or 1
        try:
            return _cut_and_land(cutter, day, story)
        finally:
            lock.write_text("")  # emptied, never removed (see _claim), so no land waits on a pid the system hands out again


def _cut_and_land(cutter, day: str, story: str) -> int:
    """Commits the cut in a worktree of origin/main and lands it, so the installed checkout only fast-forwards (#785). `land` retries
    while main moves for up to ten minutes and ends sooner only on a rebase conflict or failed validation (#784, #789)."""
    subprocess.run(["git", "-C", str(OC_ROOT), "fetch", "-q", "origin"], capture_output=True)
    folder = placement_config().worktrees  # the one worktrees folder, even when the checkout sits in it (#1842)
    made = not folder.exists()
    wt = folder / f"oc-cut-{day}"
    if wt.exists():
        print(f"version-cut: {wt} already exists. Land it or remove it, then cut again")
        return 1
    added = subprocess.run(["git", "-C", str(OC_ROOT), "worktree", "add", "-b", f"version-cut-{day}", str(wt), "origin/main"], capture_output=True, text=True)
    if added.returncode:
        print(f"version-cut: could not add a worktree: {added.stderr.strip()}")
        return 1
    try:
        _, version = cutter.cut(wt, day, "origin/main")
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"version-cut: no version cut: {exc}")
        _discard(wt, day, made)
        return 1
    if not version:
        _discard(wt, day, made)
        return 0
    cutter.commit_cut(wt, version, story)
    code = cmd_land.command_land([str(wt), story.lstrip("#")])
    if code:
        _queue_denial(wt, story.lstrip("#"))
    return code


def _discard(wt, day: str, made: bool) -> None:
    """Remove the cut's worktree and branch when nothing was cut, even with half-written files, so the run leaves nothing behind (#1035).
    The worktrees folder the cut made goes too once empty (#1842)."""
    subprocess.run(["git", "-C", str(OC_ROOT), "worktree", "remove", "--force", str(wt)], capture_output=True)
    subprocess.run(["git", "-C", str(OC_ROOT), "branch", "-D", f"version-cut-{day}"], capture_output=True)
    if made:
        with contextlib.suppress(OSError):  # not empty when another worktree lives there
            wt.parent.rmdir()


def _queue_denial(wt, story: str) -> None:
    """Queue a push the permission classifier denied, read from the land log (#787)."""
    log = cmd_land.log_dir() / f"land-{cmd_land._repo_name(wt)}-{story}.log"
    if log.is_file() and denials.record("git push origin HEAD:main", log.read_text(errors="replace"), "version-cut", str(wt)):
        print("version-cut: the push was denied. The exact command is in the owner queue (`olivercode owner list`).")


def command_docs_check() -> int:
    return load("docs_check").main([str(OC_ROOT)])
