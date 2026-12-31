"""The placement guard's gate: a clone, worktree or `gh repo create` made outside its home, and a scratch file in a guarded folder.
placement.py holds where things live, and scripts/hooks/placement_guard.py calls these checks on each Bash command."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path

from lib import policy, repo_state
from lib.placement import LOOSE_ALLOWED, LOOSE_PLACES, Config, _p, belongs_to_other_device, config, inside

# A scratch name: out-*, scratch-*, tmp-*, *-copy or *-backup*. A word whose directory is a guarded folder and whose name fits is refused.
SCRATCH_NAME = re.compile(r"(out-.*|scratch-.*|tmp-.*|.*-copy|.*-backup.*)", re.IGNORECASE)
_WRITERS = {"touch", "tee", "cp", "mv", "mkdir"}


def loose_violation(dest: Path, cfg: Config, request: Callable[[], str] = lambda: "") -> str:
    """The refusal text when `dest` is under a watch root or the iCloud folder and sits in no repo, worktree, allowOutside folder or the work folder, or ''.
    A place the user's `request` (their messages in this chat, read only when needed) asks for is allowed: a folder as "my NAME", "to NAME", "on (the) NAME", "NAME folder" or a path ending in it, a file by its full name."""
    if not cfg.watch:
        return ""
    dest = dest.resolve()
    places = [*cfg.watch, *(Path.home() / p for p in LOOSE_PLACES)]
    home = next((p for p in places if inside(dest, p)), None)
    if home is None or dest.relative_to(home).parts[:1] and dest.relative_to(home).parts[0] in LOOSE_ALLOWED or any(inside(dest, k) for k in (cfg.root, cfg.work, cfg.worktrees, *cfg.allow)):
        return ""
    if any((folder / ".git").exists() for folder in (dest, *dest.parents)):
        return ""
    asked = request()
    folders = (home.name, *dest.relative_to(home).parts[:-1])
    if any(re.search(rf"(?:(?<![\w-])(?:my|to|on(?:\s+the)?)\s+|/){re.escape(n)}(?![\w-])|(?<![\w-]){re.escape(n)}\s+folder", asked, re.I) for n in folders) \
            or re.search(rf"(?<![\w-]){re.escape(dest.name)}(?![\w-])", asked, re.I):
        return ""
    return f"{dest.name} is outside every repo, so write it in {cfg.work}/ instead, or the user can name the place to allow it. See docs/RULES.md, Work folder."


def write_violation(tool_input: dict, cwd: Path, cfg: Config | None = None, request: Callable[[], str] = lambda: "") -> str:
    """The refusal text when the Write or Edit tool names a file that is loose (see loose_violation), or ''."""
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    return loose_violation(cwd / _p(path), cfg or config(), request) if path else ""


def scratch_violation(command_words: list[str], cwd: Path, cfg: Config | None = None, request: Callable[[], str] = lambda: "") -> str:
    """The refusal text when a command writes or redirects a scratch-named file into the session folder, ~/Documents or the worktrees folder,
    or any file that is loose (see loose_violation), or ''. A name the owner's `request` (read only when a name fits) mentions is a deliverable and stays allowed."""
    cfg = cfg or config()
    words = list(command_words)
    targets = policy.redirect_targets(words, own=True)
    if words[:1] and Path(words[0]).name in _WRITERS:
        args = [w for w in words[1:] if not w.startswith("-") and not w.startswith(">")]
        targets += args[-1:] if Path(words[0]).name in ("cp", "mv") else args  # a cp or mv source is read, not written
    guarded = [cwd.resolve(), (Path.home() / "Documents").resolve(), cfg.worktrees.resolve()]
    for target in targets:
        target = os.path.expandvars(target)
        if "$" in target:  # an unexpanded variable names no known place
            continue
        dest = (cwd / _p(target)).resolve()
        if loose := loose_violation(dest, cfg, request):
            return loose
        if cfg.watch and SCRATCH_NAME.fullmatch(dest.name) and dest.parent in guarded and dest.name not in request():
            return f"{dest.name} is a scratch file, so write it in {cfg.work}/ instead. See docs/RULES.md, File locations."
    return ""


_VALUE_OPTIONS_ADD = {"-b", "-B", "--reason"}
_VALUE_OPTIONS_CLONE = {"-b", "--branch", "--depth", "-o", "--origin", "--reference", "--separate-git-dir",
                        "--template", "-c", "--config", "-j", "--jobs", "--filter", "-u", "--upload-pack", "--shallow-since"}


def _positional(args: list[str], value_options) -> list[str]:
    """The arguments that are not options, skipping the value each of `value_options` takes."""
    skip, positional = False, []
    for a in args:
        if skip:
            skip = False
        elif a in value_options:
            skip = True
        elif not a.startswith("-"):
            positional.append(a)
    return positional


def violation(command_words: list[str], cwd: Path, cfg: Config | None = None) -> str:
    """The refusal text when `git worktree add` or `git clone` would create a checkout outside its home, or ''."""
    cfg = cfg or config()
    words = list(command_words)
    if "git" not in words:
        return ""
    rest = words[words.index("git") + 1:]
    while rest and rest[0].startswith("-"):
        if rest[0] == "-C" and len(rest) > 1:
            cwd = cwd / _p(rest[1])  # git resolves every relative path from the -C folder
        rest = rest[2:] if rest[0] in policy.GIT_VALUE_OPTIONS else rest[1:]
    if rest[:2] == ["worktree", "add"]:
        positional = _positional(rest[2:], _VALUE_OPTIONS_ADD)
        if not positional:
            return ""
        dest = (cwd / _p(positional[0])).resolve()
        if not inside(dest, cfg.worktrees) and not any(inside(dest, a) for a in cfg.allow):
            return (f"Worktrees live under {cfg.worktrees.name}, so this one goes in {cfg.worktrees.name}/{dest.name}. "
                    "See docs/RULES.md, File locations.")
    elif rest[:1] == ["clone"]:
        positional = _positional(rest[1:], _VALUE_OPTIONS_CLONE)
        if not positional:
            return ""
        name = re.sub(r"\.git$", "", positional[0].rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1])
        dest = (cwd / _p(positional[1])).resolve() if len(positional) > 1 else (cwd / name).resolve()
        if not inside(dest, cfg.root) and not any(inside(dest, a) for a in cfg.allow):
            return f"Repos live under the repo root, so clone it as {dest.name}. See docs/RULES.md, File locations."
        owner = re.search(r"github\.com[:/]([^/:\s]+)/", positional[0])
        if belongs_to_other_device(name, f"{owner.group(1)}/{name}" if owner else None):
            return f"{name} belongs to another device and never lives on this machine, so do not clone it. See docs/RULES.md, Execution."
    return ""


def repo_create_violation(command_words: list[str], cwd: Path) -> str:
    """The refusal text when `gh repo create` would publish a folder that has no origin, or ''.
    An agent never creates a GitHub repo for a folder: a folder without an origin is reported to the owner (#637)."""
    words = list(command_words)
    if "gh" not in words:
        return ""
    rest = words[words.index("gh") + 1:]
    if rest[:2] != ["repo", "create"]:
        return ""
    args = rest[2:]
    source = None
    for i, a in enumerate(args):
        if a == "--source" and i + 1 < len(args):
            source = args[i + 1]
        elif a.startswith("--source="):
            source = a.split("=", 1)[1]
    positional = _positional(args, {"--source", "-d", "--description", "-h", "--homepage", "-g", "--gitignore", "-l", "--license",
                                    "-p", "--template", "-r", "--remote", "--team"})
    if source is None and positional:
        return ""  # a new empty repo by name touches no folder
    folder = (cwd / _p(source)).resolve() if source else cwd.resolve()
    if (folder / ".git").exists() and repo_state.origin(folder, timeout=30):
        return ""
    return (f"{folder.name} has no origin, and no agent creates a GitHub repo for a folder: report the folder to the owner "
            "and stop. See docs/RULES.md, Execution.")
