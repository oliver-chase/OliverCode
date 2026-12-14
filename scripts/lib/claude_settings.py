"""OliverCode's entries in Claude Code's user settings, merged in without touching anything else.

`~/.claude/settings.json` belongs to the operator: permissions, theme, model and any hook
they wrote. Install adds the hook entries in MANAGED, the ALLOW permission rules, the auto-memory switch
(`autoMemoryEnabled: false`) and the AUTOMODE rules, and this checkout's status band mod in `env.CLAUDE_CODE_PLUGIN_DIRS` (`remove` takes it out), and nothing else. It recognises its own entries by the command
form `_command()` writes (or the older `python3 "<path>"`) for a `.py` script directly under a
`scripts/hooks/` folder of an OliverCode checkout (see `_is_managed`), so a re-install replaces every
one of them, also after the checkout moves or a script is cut, and never edits, duplicates or removes
the operator's, even one that runs a script of the same name. `remove` takes out those hook
entries by the same rule, and the ALLOW rules install added, the auto-memory switch and the AUTOMODE
rules, for `olivercode uninstall`.

The hooks point at the scripts in this checkout, so an edit here takes effect in the next
session with no reinstall.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
from pathlib import Path

from lib import local_config

OC_ROOT = local_config.OC_ROOT  # the checkout this file ships in

HOOKS_DIR = Path(__file__).resolve().parent.parent / "hooks"
# (event, matcher or None, script). Stop and UserPromptSubmit take no matcher.
MANAGED = (
    ("SessionStart", "startup", "session_check.py"),
    ("PreToolUse", "Bash|Edit|Write|MultiEdit|NotebookEdit|Agent|Task|Monitor", "pretool_guard.py"),
    ("PostToolUse", "Bash", "gh_watch.py"),
    ("PostToolUseFailure", "Bash", "gh_watch.py"),  # a refused gh call that exits with an error
    ("Stop", None, "early-stop-guard.py"),
    ("Stop", None, "wip_save.py"),
    ("UserPromptSubmit", None, "status_hint.py"),
)
TIMEOUT_S = 10
# Claude Code's auto-memory switch. A checkout that keeps its memory in MEMORY_DIR has that memory loaded every session, so the
# auto memory Claude Code would write is redundant and its instructions cost tokens. Install sets it false (#1686).
AUTO_MEMORY = "autoMemoryEnabled"
MEMORY_DIR = ".claude-optimization/memory"
# Tools a session needs without a permission prompt: continuing a subagent and worktree cleanup. Install adds the ones the
# owner lacks to permissions.allow beside the owner's entries, records them, and uninstall takes out only those (#1859);
# health reports any missing.
ALLOW = (
    "SendMessage",
    "Bash(olivercode clean*)",
    "Bash(git worktree prune*)",
)
# Rules an earlier install added for a session handoff that #1778 and #1944 removed. Install takes them out of an older file (#2463).
RETIRED_ALLOW = (
    "mcp__ccd_session__start_session",
    "mcp__ccd_session__dismiss_task",
    "mcp__ccd_session_mgmt__stop_session",
    "mcp__ccd_session_mgmt__send_message",
    "mcp__ccd_session_mgmt__detach_session",
)

# One line per ALLOW entry on what it permits, shown by `olivercode install --show-allow` before install writes them.
ALLOW_WHY = {
    "SendMessage": "continue a subagent that already ran",
    "Bash(olivercode clean*)": "remove closed stories' work, bundled first, and merged worktrees",
    "Bash(git worktree prune*)": "clear the records of worktrees already deleted",
}


def allow_lines(settings_path: Path) -> list[str]:
    """One line per ALLOW rule: whether the settings hold it, the rule and what it permits."""
    lacking = set(missing_allow(settings_path))
    return [f"  [{'WILL ADD' if a in lacking else 'PRESENT'}] {a}: {ALLOW_WHY[a]}" for a in ALLOW]


# The autoMode rules a builder start needs, so auto mode never denies the session that runs a backlog story. Only the
# owner's own terminal run of install writes them (an agent editing its own oversight settings is what auto mode refuses),
# so an agent run prints them for the owner to add.
AUTOMODE = {  # names the checkout they were written for (#719)
    "environment": (
        "OliverCode runs on this machine as one owner thread. The owner's thread starts headless builder sessions "
        "through OliverCode's runner (olivercode drain), each builder works one backlog story in its own "
        "worktree and ends with a commit, and the runner validates and lands that commit. The user has approved this standing workflow.",
        f"OliverCode's own repo is {OC_ROOT}. Its pre-push gate requires a passing scripts/validate.sh "
        "run on the exact tree being pushed.",
    ),
}
# The two autoMode "allow" strings an earlier install wrote for the retired session handoff (#2463). The owner's terminal
# install takes them out of an older file.
RETIRED_AUTOMODE = (
    "Starting, messaging, titling, pinning, detaching or stopping Claude Code desktop sessions "
    "(mcp__ccd_session__start_session, mcp__ccd_session_mgmt__*) to run a builder for a backlog story, "
    "when the prompt names that story",
    "Listing Claude Code desktop sessions (mcp__ccd_session_mgmt__list_sessions) to find the session that runs "
    "a story's builder",
)


DEFAULTS = "$defaults"


def automode_block() -> str:
    """The autoMode block as JSON, for the owner to paste into settings.json."""
    return json.dumps({"autoMode": {k: [DEFAULTS, *v] for k, v in AUTOMODE.items()}}, indent=2)


# The runner every entry uses: exit 0 and do nothing when the script file is gone, since python's exit 2 on a missing
# file would block the prompt or tool call it hooks (#1270). Otherwise exec python3, so stdin, stdout and the exit code pass through.
_RUN = """sh -c 'test -f "$0" || exit 0; exec python3 "$0"'"""


def _command(script: str, hooks_dir: Path) -> str:
    return f'{_RUN} "{hooks_dir / script}"'


# The form _command() writes, or the older `python3 "<path>"` an earlier install wrote: a `.py` script directly in a scripts/hooks folder.
_RUNNER = rf'(?:{re.escape(_RUN)}|python3)'
_HOOK_COMMAND = re.compile(_RUNNER + r' "(.+)/scripts/hooks/([^/"]+\.py)"')


def _hook_parts(handler: dict) -> tuple[Path, str] | None:
    """(checkout root, script name) for a handler in either command form, else None."""
    cmd = handler.get("command", "") if isinstance(handler, dict) else ""
    m = _HOOK_COMMAND.fullmatch(cmd) if isinstance(cmd, str) else None
    return (Path(m.group(1)), m.group(2)) if m else None


def _is_managed(handler: dict, oc_root: Path = OC_ROOT) -> bool:
    """True for an entry that runs a script in an OliverCode checkout's scripts/hooks, whether or not this version ships it:
    the checkout root is this one, or holds scripts/olivercode, or is gone from disk. An entry in install's exact command
    form under a root that no longer exists can only fail, and the old form blocks the prompt when it does, so it goes.
    A root that exists without scripts/olivercode is someone else's project, and a script outside scripts/hooks is never matched."""
    parts = _hook_parts(handler)
    if not parts:
        return False
    root = parts[0]
    if root == oc_root or (root / "scripts" / "olivercode").exists():
        return True
    return not root.exists()


def keeps_memory(oc_root: Path = OC_ROOT) -> bool:
    """True when this checkout keeps the memory sessions read, in MEMORY_DIR (#1686)."""
    return (oc_root / MEMORY_DIR).is_dir()


def _check_shape(settings) -> None:
    """Refuse a settings file this merge could only rewrite by guessing what the owner meant."""
    if not isinstance(settings, dict):
        raise ValueError("the file is not a JSON object")
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError('"hooks" is not an object')
    for event, groups in hooks.items():
        if not isinstance(groups, list) or not all(isinstance(g, dict) and isinstance(g.get("hooks", []), list) for g in groups):
            raise ValueError(f'"hooks.{event}" is not a list of hook groups')


def _read(settings_path: Path) -> dict:
    """The parsed settings file, `{}` when it is absent or blank. Raises ValueError for bad JSON or a shape `_check_shape` refuses,
    and OSError for an unreadable file; each caller decides what those mean for it."""
    if not settings_path.is_file():
        return {}
    text = settings_path.read_text()
    current = json.loads(text) if text.strip() else {}
    _check_shape(current)
    return current


def _strip_managed(hooks: dict, oc_root: Path = OC_ROOT) -> dict:
    """Each event's hook groups with OliverCode's handlers taken out. A group that held only those handlers is
    dropped, and an event left with no group maps to an empty list."""
    out = {}
    for event, groups in hooks.items():
        out[event] = []
        for group in groups:
            kept = [h for h in group.get("hooks", []) if not _is_managed(h, oc_root)]
            # A group the operator left empty stays as it was, so install does not rewrite the file on every run.
            if kept or not group.get("hooks"):
                out[event].append({**group, "hooks": kept})
    return out


PLUGIN_DIRS = "CLAUDE_CODE_PLUGIN_DIRS"  # the env list Claude Code loads mods from, split by the path separator
MOD = "core/mods/status-band"  # the strip above the message box


def _with_mod(env: dict, root: Path, on: bool) -> dict:
    """ENV with this checkout's mod folder in the PLUGIN_DIRS list (ON) or out of it, and every other entry kept. The mod folder of any
    checkout leaves the list, so a moved checkout leaves no old path. An emptied list is dropped."""
    dirs = [d for d in str(env.get(PLUGIN_DIRS) or "").split(os.pathsep) if d and Path(d).parts[-3:] != Path(MOD).parts] + [str(root / MOD)] * on
    out = {k: v for k, v in env.items() if k != PLUGIN_DIRS}
    return {**out, PLUGIN_DIRS: os.pathsep.join(dirs)} if dirs else out


def _write(settings_path: Path, settings: dict) -> None:
    # Write through a symlinked settings.json to its target, so the link survives, and
    # keep the file's mode, so a private 0600 file stays private.
    target = settings_path.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(settings, indent=2) + "\n")
    if target.exists():
        os.chmod(tmp, stat.S_IMODE(target.stat().st_mode))
    tmp.replace(target)  # one rename, so a crash never leaves half a settings file


def merge(settings: dict, hooks_dir: Path = HOOKS_DIR, allow_rules: bool = True, auto_memory: bool = False) -> dict:
    """Return settings with OliverCode's hooks current and every other key and hook unchanged.
    `allow_rules` False adds no ALLOW entry (the owner's no, #1704). Retired allow rules (RETIRED_ALLOW) are removed from the owner's list.
    `auto_memory` adds AUTO_MEMORY false when the checkout keeps its memory and the settings name no value for it (#1686).
    Raises ValueError for a settings shape it cannot merge into."""
    _check_shape(settings)
    out = json.loads(json.dumps(settings))  # deep copy; the caller's dict stays as read
    hooks = out.setdefault("hooks", {})
    # A fixed event order, so a re-install never churns the file.
    hooks.update(_strip_managed({e: hooks.get(e, []) for e in dict.fromkeys([e for e, _, _ in MANAGED] + list(hooks))}, hooks_dir.parent.parent))
    for event, matcher, script in MANAGED:
        group = {"hooks": [{"type": "command", "command": _command(script, hooks_dir), "timeout": TIMEOUT_S}]}
        if matcher:
            group = {"matcher": matcher, **group}
        hooks[event].append(group)
    out["hooks"] = {e: g for e, g in hooks.items() if g}
    perms = out.get("permissions", {})
    if not isinstance(perms, dict) or not isinstance(perms.get("allow", []), list):
        raise ValueError('"permissions.allow" is not a list')
    if "allow" in perms:
        out["permissions"]["allow"] = [a for a in perms["allow"] if a not in RETIRED_ALLOW]
    if allow_rules:  # a no to the rules writes no permissions block at all (#2266)
        allow = out.setdefault("permissions", {}).setdefault("allow", [])
        allow.extend(a for a in ALLOW if a not in allow)
    if auto_memory and keeps_memory(hooks_dir.parent.parent):
        out.setdefault(AUTO_MEMORY, False)  # a value the owner set stays
    env = out.get("env", {})
    if not isinstance(env, dict):
        raise ValueError('"env" is not an object')
    out["env"] = _with_mod(env, hooks_dir.parent.parent, True)
    return out


def missing_allow(settings_path: Path) -> list[str]:
    """The ALLOW entries the settings lack."""
    try:
        allow = (json.loads(settings_path.read_text()).get("permissions") or {}).get("allow") or []
    except (OSError, ValueError, AttributeError):
        allow = []
    return [a for a in ALLOW if a not in allow]


def dead(settings_path: Path) -> list[str]:
    """The managed-form hook commands in the settings whose script file does not exist. Only the older python3 path form blocks
    on one (python exits 2 and blocks every tool call it matches), so health fails on one (#1270)."""
    try:
        current = _read(settings_path)
    except (OSError, ValueError):
        return []
    out = []
    for groups in (current.get("hooks") or {}).values():
        for g in groups:
            for h in g.get("hooks", []):
                cmd = h.get("command", "") if isinstance(h, dict) else ""
                parts = _hook_parts(h)
                if parts and _is_managed(h) and not (parts[0] / "scripts" / "hooks" / parts[1]).exists():
                    out.append(cmd)
    return out


def missing(settings_path: Path, hooks_dir: Path = HOOKS_DIR) -> list[str]:
    """The managed hook scripts this checkout's install would add and the settings lack."""
    try:
        current = _read(settings_path)
    except (OSError, ValueError):
        current = {}
    present = {(event, h.get("command")) for event, groups in (current.get("hooks") or {}).items()
               for g in groups for h in g.get("hooks", []) if isinstance(h, dict)}
    # an old-form entry counts as missing, so install rewrites it
    return [script for event, _, script in MANAGED if (event, _command(script, hooks_dir)) not in present]


def install(settings_path: Path, hooks_dir: Path = HOOKS_DIR, auto_memory: bool = True) -> str:
    """Write the merged settings. Returns "added", "updated" or "already". `auto_memory` False leaves AUTO_MEMORY alone (#1686).
    Raises ValueError, leaving the file untouched, when it is not JSON or has a shape the merge refuses."""
    current = _read(settings_path)
    merged = merge(current, hooks_dir, allow_rules=local_config.add_allow_rules(), auto_memory=auto_memory)
    if merged == current:
        return "already"
    _write(settings_path, merged)
    return "updated" if current.get("hooks") else "added"


def managed_hooks(settings: dict) -> dict:
    """Only OliverCode's hook entries from the owner's settings, in the `hooks` shape, so a project-only headless run keeps its gates and guards and nothing else of the owner's (#911)."""
    hooks = settings.get("hooks") if isinstance(settings, dict) else None
    if not isinstance(hooks, dict):
        return {}
    out = {}
    for event, groups in hooks.items():
        kept = [{**g, "hooks": [h for h in g.get("hooks", []) if _is_managed(h)]} for g in groups if isinstance(g, dict)]
        kept = [g for g in kept if g["hooks"]]
        if kept:
            out[event] = kept
    return out


def without(settings: dict, oc_root: Path = OC_ROOT, auto_memory: bool = False, allow: tuple | list = ()) -> dict:
    """Return settings with every OliverCode hook entry taken out and everything else as it was.
    An event, or the "hooks" key itself, that only OliverCode's entries filled is dropped.
    `auto_memory` True also drops AUTO_MEMORY when it is false, the value install set (#1686); any other value stays.
    `allow` names the ALLOW rules install added (its record), so a rule the owner had before install stays (#1859).
    Raises ValueError for a settings shape it cannot read safely."""
    _check_shape(settings)
    out = json.loads(json.dumps(settings))
    perms = out.get("permissions")
    if isinstance(perms, dict) and any(a in (perms.get("allow") or []) for a in allow):
        perms["allow"] = [a for a in perms["allow"] if a not in allow]
        if not perms["allow"]:
            del perms["allow"]
        if not perms:
            del out["permissions"]
    if auto_memory and out.get(AUTO_MEMORY) is False:
        del out[AUTO_MEMORY]
    am = out.get("autoMode")
    if isinstance(am, dict) and any(r in (am.get(k) if isinstance(am.get(k), list) else []) for k, rs in AUTOMODE.items() for r in rs):
        for key, rules in AUTOMODE.items():
            if isinstance(am.get(key), list):
                am[key] = [r for r in am[key] if r not in rules]
                if am[key] in ([], [DEFAULTS]):
                    del am[key]
        if not am:
            del out["autoMode"]
    if isinstance(out.get("env"), dict) and PLUGIN_DIRS in out["env"]:
        env = _with_mod(out["env"], oc_root, False)
        out["env"] = env
        if not env:
            del out["env"]
    if "hooks" not in out:
        return out
    stripped = _strip_managed(out["hooks"], oc_root)
    if stripped == out["hooks"]:
        return out  # nothing of OliverCode's here, so the owner's layout stays byte for byte
    out["hooks"] = {e: g for e, g in stripped.items() if g}
    if not out["hooks"]:
        del out["hooks"]
    return out


def remove(settings_path: Path, oc_root: Path = OC_ROOT, auto_memory: bool = False, allow: tuple | list = ()) -> str:
    """Take OliverCode's hook entries out of the settings file, the ALLOW rules and AUTO_MEMORY that install added (`allow`, `auto_memory`).
    Returns "removed", "deleted" or "absent". When nothing but OliverCode's entries was in a plain file, the file itself
    goes, since Claude Code reads an absent settings file and `{}` the same way.
    Raises ValueError, leaving the file untouched, when it is not JSON or has a shape it refuses."""
    if not settings_path.is_file():
        return "absent"
    current = _read(settings_path)
    cleaned = without(current, oc_root, auto_memory, allow)
    if cleaned == current:
        return "absent"
    if not cleaned and not settings_path.is_symlink():  # a linked file is the owner's to keep
        settings_path.unlink()
        return "deleted"
    _write(settings_path, cleaned)
    return "removed"


def automode_missing(settings: dict) -> bool:
    """True when the settings lack any of the AUTOMODE rules."""
    am = settings.get("autoMode") if isinstance(settings, dict) else None
    am = am if isinstance(am, dict) else {}
    return any(r not in (am.get(k) if isinstance(am.get(k), list) else []) for k, rules in AUTOMODE.items() for r in rules)


def _backup_settings(settings_path: Path) -> Path | None:
    """Copy the settings aside to `settings.json.pre-olivercode`, replacing the copy an earlier install made, so one backup is kept."""
    if not settings_path.is_file():
        return None
    backup = settings_path.with_name(settings_path.name + ".pre-olivercode")
    backup.unlink(missing_ok=True)
    shutil.copy2(settings_path, backup)  # copies the mode too, so a private 0600 file stays private (#1859)
    return backup


def _stale_rules(rules: tuple, existing: list) -> list:
    """Entries in `existing` that are one of `rules` written for another checkout path, so a moved checkout leaves no old path behind (#1035)."""
    root = str(OC_ROOT)
    shapes = [re.compile("^" + "(.+?)".join(re.escape(part) for part in r.split(root)) + "$", re.S) for r in rules if root in r]
    return [e for e in existing if isinstance(e, str) and e not in rules and any(m.match(e) for m in shapes)]


def install_automode(settings_path: Path) -> tuple[str, Path | None]:
    """Add the AUTOMODE rules beside the owner's own, after backing the settings up. Returns ("added" or
    "already", the backup path or None). Raises ValueError, leaving the file untouched, for an unreadable shape."""
    current = _read(settings_path)
    am = current.get("autoMode", {})
    if not isinstance(am, dict) or any(not isinstance(am.get(k, []), list) for k in AUTOMODE):
        raise ValueError('"autoMode" is not an object of lists')
    retired = any(e in RETIRED_AUTOMODE for lst in am.values() if isinstance(lst, list) for e in lst)
    if not automode_missing(current) and not retired:
        return "already", None
    backup = _backup_settings(settings_path)
    out = json.loads(json.dumps(current))
    am = out.setdefault("autoMode", {})
    for key in am:  # the retired session-handoff strings come out of every list (#2463)
        if isinstance(am[key], list):
            am[key] = [e for e in am[key] if e not in RETIRED_AUTOMODE]
    for key, rules in AUTOMODE.items():
        lst = am.setdefault(key, [DEFAULTS])
        gone = _stale_rules(rules, lst)
        lst[:] = [e for e in lst if e not in gone]
        lst.extend(r for r in rules if r not in lst)
    _write(settings_path, out)
    return "added", backup
