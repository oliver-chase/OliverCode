"""Launcher commands `install` and `uninstall`: link this checkout into ~/.claude and back out again."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from lib import launchd
from lib.cli import check_python, gap_line
from lib.local_config import claude_dir as _claude_dir
from lib.local_config import DEFAULTS, design_file, load_local, local_path, is_maintainer, private_repos, setting, voice_file
from lib.local_config import from_update as _from_update
from lib.local_config import save_local

from lib import claude_settings as _claude_settings
from lib import agent_loop, cmd_guide, failure_log, gh_budget, owner_queue, placement, repo_repair, saved_state, storage
from lib.cmd_repo import command_repos
from lib.cli import COMMANDS, first_sentence
from lib.health_chat import (COMPACT_BUFFER, AUTO_COMPACT_KEY, AUTO_COMPACT_RECORD, wanted_window, auto_compact_record, compaction_choices,
                             low_window, low_window_note)
from lib.health_checks import _check_install_settings, main_checkout_exists, role_line
from lib import launcher as _launcher
from lib import repo_gates as _repo_gates
from lib.skills_catalog import skill_dirs
from lib.skill_links import broken_links as _broken_links, link_state


BACKUP_SUFFIX = ".pre-olivercode"


def _backups(path: Path) -> list[Path]:
    """Install's backups of path, oldest first: `<name>.pre-olivercode`, then `.2`, `.3`..."""
    if not path.parent.is_dir():
        return []
    found = []
    for b in path.parent.iterdir():
        if not b.name.startswith(path.name + BACKUP_SUFFIX):
            continue
        rest = b.name[len(path.name + BACKUP_SUFFIX):]
        if rest == "" or (rest[:1] == "." and rest[1:].isdigit()):
            found.append((int(rest[1:]) if rest else 1, b))
    return [b for _, b in sorted(found)]


INSTALL_RECORD = ".olivercode-install.json"

# The first install's closing text: how work runs, the first steps and the habits that keep it cheap, in 20 lines at most (#972, #991).
LIMITS_LINE = (
    "OliverCode sizes its builders and validation turns to this computer and saves no number.\n"
    "To pin one, set maxBuilders or validationTurns in olivercode.local.json; "
    "add its name to fixedLimits to keep it as set.")
INTRODUCTION = """How OliverCode works
  You work in one thread and say what you want. """ + cmd_guide.HOW_WORK_RUNS[0] + """
  `olivercode drain REPO` builds a story in one fresh headless Claude session, and the runner validates it and lands it for you.
  """ + cmd_guide.THREAD_LINE + """

First steps, in order
  1. Choose your repos: olivercode repos
  2. Check this machine: olivercode health
  3. File your first story: say what you want in Claude Code, then build it with `olivercode drain REPO`. The one-story rule is stated in `CLAUDE.md`.

Using it well
""" + "\n".join(f"  {habit}" for habit in cmd_guide.USING_IT_WELL) + """
Run `olivercode guide` for the full overview."""

# Install cannot sign the owner in or set their git identity, and a session or a pipe never reaches the board step that checks gh (#1509).
OWNER_STEPS = """Steps only you can take, which install cannot do for you (skip any you have done)
  gh auth login                              sign in to GitHub
  gh auth refresh -s project                 add the project scope the board needs
  claude                                     sign in to Claude Code, then exit
  git config --global user.name "Your Name"
  git config --global user.email "<your email>\""""


def closing_lines() -> str:
    """Install's last lines on every install: the status steps from `olivercode guide status` and a pointer to the adoption skill."""
    steps = "\n".join(f"  {step}" for step in cmd_guide.status_steps())
    return f"""Follow your work (`olivercode guide status` prints these again)
{steps}

{LIMITS_LINE}

Walk through the rest of setup: say "set up OliverCode" in Claude Code, and the olivercode-adoption skill takes you through it."""


def _managed_links(oc_root: Path) -> dict[str, Path]:
    """Each link install makes, as its path under ~/.claude -> its source relative to the checkout."""
    links = {**launchd.RULE_LINKS, **launchd.AGENT_LINKS}
    for skill in skill_dirs(oc_root / "skills"):
        links[f"skills/{skill.name}"] = Path("skills") / skill.name
    return links


def override_dir() -> Path:
    """This device's skill overrides, `~/.olivercode/skills`, outside every checkout."""
    return saved_state.path("skills/")


def wanted_skills(oc_root: Path) -> dict[str, Path]:
    """Each skill name -> the folder ~/.claude/skills links to: an override wins over the shipped skill."""
    wanted = {skill.name: skill for skill in skill_dirs(oc_root / "skills")}
    over = override_dir()
    if over.is_dir():
        for folder in sorted(over.iterdir()):
            if folder.is_dir() and not folder.name.startswith("."):
                wanted[folder.name] = folder
    return wanted


def _is_managed(link: Path, oc_root: Path) -> bool:
    """True for a link into this checkout's skills or into the override folder: install wrote it, so install may move it."""
    target = link.resolve()
    return any(target.is_relative_to(base.resolve()) for base in (oc_root / "skills", override_dir()))


def _load_record(claude_dir: Path) -> dict | None:
    """The install record as a dict. None when no install has written one; an unreadable record counts as empty."""
    path = claude_dir / INSTALL_RECORD
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_record(claude_dir: Path) -> dict | None:
    """The links the last install wrote, as path under ~/.claude -> stored target. None when no install has written a record."""
    record = _load_record(claude_dir)
    links = (record or {}).get("links", {})
    return None if record is None else links if isinstance(links, dict) else {}


# shortcut: only these files and definitions count as install code, with the hook registrations in claude_settings; add one when install sets up something from it
SETUP_FILES = ("scripts/lib/cmd_install.py", "scripts/lib/claude_settings.py", "scripts/lib/launcher.py", "scripts/lib/launchd.py")
# Files that change for other reasons too, so only the definitions install writes from count: the compaction window and the scheduled jobs.
SETUP_DEFINITIONS = {"scripts/lib/health_chat.py": ("AUTO_COMPACT_KEY",),
                     "scripts/lib/local_config.py": ("DEFAULTS",),
                     "scripts/lib/maintain.py": ("LABEL", "plist"),
                     "scripts/lib/cmd_ghreplay.py": ("LABEL", "plist")}


def _definitions(path: Path, names: tuple[str, ...]) -> str:
    """The source of the module-level assignments and functions in path that names lists."""
    source = path.read_text(encoding="utf-8") if path.is_file() else ""
    return "\n".join(ast.get_source_segment(source, node) for node in ast.parse(source).body
                     if any(getattr(t, "id", getattr(t, "name", None)) in names for t in getattr(node, "targets", [getattr(node, "target", node)])))


def setup_stamp(oc_root: Path) -> str:
    """A digest of what install sets up from this checkout: SETUP_FILES, SETUP_DEFINITIONS and the names of the shipped skills."""
    digest = hashlib.sha256()
    for path in (oc_root / name for name in SETUP_FILES):
        digest.update(hashlib.sha256(path.read_bytes() if path.is_file() else b"").digest())
    for name, names in SETUP_DEFINITIONS.items():
        digest.update(hashlib.sha256(_definitions(oc_root / name, names).encode()).digest())
    digest.update("\n".join(skill.name for skill in skill_dirs(oc_root / "skills")).encode())
    return digest.hexdigest()


def install_is_behind(claude_dir: Path, oc_root: Path) -> bool:
    """True when an install record exists and its stamp is not this checkout's, as after a record from a release that wrote none."""
    record = _load_record(claude_dir)
    return record is not None and record.get("stamp") != setup_stamp(oc_root)


WALKTHROUGH = "Ask Claude for a walkthrough of these, or run `olivercode guide tour` for every feature and setting."


def shipped_features(oc_root: Path) -> dict[str, dict[str, str]]:
    """Each command, skill and mode this checkout ships, by kind: name -> the one line `olivercode guide tour` gives it."""
    commands: dict[str, str] = {}
    for cmd, desc in COMMANDS:
        commands.setdefault(cmd.split()[1], first_sentence(desc))
    return {"commands": commands, "skills": dict(cmd_guide.skill_triggers(oc_root)),
            "modes": {name: line for name, line in cmd_guide.MODE_LINES.items()}}


def new_features(claude_dir: Path, shipped: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    """What the checkout ships that the install record does not hold, by kind. A first install has no record and names nothing."""
    record = _load_record(claude_dir)
    if record is None:
        return {}
    known = record.get("shipped") or {}
    return {kind: {name: line for name, line in lines.items() if name not in known.get(kind, ())} for kind, lines in shipped.items()}


def new_features_text(features: dict[str, dict[str, str]]) -> str:
    """The section install prints for what it brought: each new mode with how to ask for it, then each new skill and command. Empty when nothing is new."""
    if not any(features.values()):
        return ""
    out = ["New in this OliverCode"]
    for kind, title in (("modes", "Modes, and how to ask for each"), ("skills", "Skills"), ("commands", "Commands")):
        if features.get(kind):
            out += [f"  {title}"] + [f"    {name}: {line}" for name, line in features[kind].items()]
    return "\n".join(out + ["", WALKTHROUGH])


def _write_record(claude_dir: Path, links: dict[str, str], stamp: str = "", shipped: dict | None = None) -> None:
    path = claude_dir / INSTALL_RECORD
    tmp = path.with_name(path.name + ".tmp")
    data = {"links": links, **({"stamp": stamp} if stamp else {}), **({"shipped": shipped} if shipped else {})}
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    tmp.replace(path)


def _dangling_from_install(claude_dir: Path, oc_root: Path) -> set[str]:
    """The links under ~/.claude that dangle and that the install record names, as after the checkout moved. A dangling link
    the record does not name stays, and so does every link when there is no record: it may point at a drive that is not mounted."""
    record = _read_record(claude_dir)
    if record is None:
        return set()
    managed = _managed_links(oc_root)
    return {k for k, rel in managed.items() if link_state(claude_dir / k, oc_root / rel) == "broken"
            and os.readlink(claude_dir / k) == record.get(k)}


def set_aside(path: Path, backups: list[str]) -> None:
    """Rename `path` to a free backup name, never replacing an earlier backup, and add the name to `backups`."""
    # BACKUP-COLLISION-1: rename() overwrites an existing destination on POSIX, so the
    # backup name keeps counting until it is free and no earlier backup is ever replaced.
    backup = storage.unused(path.with_name(path.name + BACKUP_SUFFIX), ".")
    path.rename(backup)
    backups.append(str(backup))


def _schedule_jobs() -> bool:
    """Load each job of install_jobs and list it with when it runs and what it changes; jobs load only on a Mac and only for the real home folder, and off macOS it prints a gap line with each job's crontab line.
    Returns False when a job did not load."""
    from lib import cmd_ghreplay, maintain
    modules = {"gh-limit": cmd_ghreplay, "maintain": maintain}
    ok = True
    if not launchd.supported():
        lines = " and ".join(f"`{launchd.cron_line(modules[job.command].plist())}`" for job in launchd.install_jobs())
        print("  [JOB] " + gap_line("No job was scheduled, because scheduling uses launchd, which only macOS has",
                                            f"add these lines with `crontab -e`: {lines}"))
    elif launchd.real_home():
        for job in launchd.install_jobs():
            if launchd.is_removed(job.label):  # the user ran its unschedule command, so install leaves it off (#1609)
                print(f"  [JOB] {job.name} is off, because you removed it. Turn it back on with `olivercode {job.command} --schedule`")
                continue
            # `maintain --fix` runs install from inside its own job, and reloading that job would kill the run
            own = os.environ.get("XPC_SERVICE_NAME") == job.label
            loaded = own or modules[job.command].schedule(True) == 0
            ok = ok and loaded
            state = "is running this install" if own else "loaded" if loaded else f"failed; run `olivercode {job.command} --schedule`"
            print(f"  [JOB] {job.name} {state}")
            print(f"        Runs {job.when}. {job.changes}")
    return ok


def _checkout_job_labels(oc_root: Path, folder: Path) -> list[str]:
    """The labels of com.olivercode.* plists in folder whose command runs this checkout's scripts/olivercode."""
    launchers = {str(oc_root / "scripts" / "olivercode"), str(oc_root.resolve() / "scripts" / "olivercode")}
    found = []
    for plist in sorted(folder.glob("com.olivercode.*.plist")) if folder.is_dir() else []:
        args = launchd.job_arguments(plist)
        if launchers & {str(a) for a in args}:
            found.append(plist.name[:-len(".plist")])
    return found


def _runs_other_checkout(plist: Path, oc_root: Path) -> bool:
    """True when the job file runs the scripts/olivercode of another checkout that still exists, so removing it would break that checkout."""
    mine = {oc_root / "scripts" / "olivercode", oc_root.resolve() / "scripts" / "olivercode"}
    return any(Path(a).name == "olivercode" and Path(a).parent.name == "scripts" and Path(a) not in mine and Path(a).is_file()
               for a in launchd.job_arguments(plist) if isinstance(a, str))


def _boot_out(folder: Path, labels) -> list[str]:
    gone = []
    for label in dict.fromkeys(labels):
        plist = folder / f"{label}.plist"
        if not plist.is_file():
            continue
        launchd.unload(label)
        plist.unlink(missing_ok=True)
        print(f"  [JOB] removed {label}")
        gone.append(label)
    return gone


def remove_jobs(oc_root: Path, stale_only: bool = False) -> list[str]:
    """Boot out and delete every com.olivercode.* launchd job this checkout can create, and any other whose command runs this checkout's scripts/olivercode; returns the labels it removed.
    With stale_only a job this code defines stays and only the others go, which is what install does; nothing is removed off macOS, since cron and systemd entries are never written."""
    if not launchd.supported():
        return []
    folder = launchd.agents_dir()
    defined = [job.label for job in launchd.install_jobs()]
    labels = ([] if stale_only else defined) + list(launchd.REMOVED_JOBS) + _checkout_job_labels(oc_root, folder)
    # a label another live checkout loaded stays, since the label is the same in every checkout
    return _boot_out(folder, [label for label in labels if not (stale_only and label in defined)
                              and not _runs_other_checkout(folder / f"{label}.plist", oc_root)])


def _retire_removed_jobs(oc_root: Path) -> None:
    """Remove the jobs of removed commands, and any other job of this checkout the code no longer defines, under the same real-home rule as the scheduled jobs."""
    if launchd.real_home():
        remove_jobs(oc_root, stale_only=True)


def owner_terminal() -> bool:
    """True when the owner runs install in their own terminal: a terminal on both ends and no Claude Code session
    around it. A session, a pipe or a scheduled job is not the owner."""
    agent = any(os.environ.get(v) for v in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID"))
    return sys.stdin.isatty() and sys.stdout.isatty() and not agent


def _install_automode(settings_path: Path) -> bool:
    """Write the autoMode rules a builder start needs, or print them for the owner to add. Returns True on a failure."""
    block = _claude_settings.automode_block()
    if not owner_terminal():
        try:
            text = settings_path.read_text() if settings_path.is_file() else ""
            current = json.loads(text) if text.strip() else {}
        except (OSError, ValueError):
            current = {}
        if _claude_settings.automode_missing(current):
            print("  [OWNER] the autoMode rules a builder start needs are not written, since only you running install in a terminal writes them.")
            print("          Run `olivercode install` yourself, or add this at the top level of ~/.claude/settings.json:")
            print("\n".join("          " + line for line in block.splitlines()))
        else:
            print("  [ALREADY] autoMode rules in ~/.claude/settings.json")
        return False
    try:
        result, backup = _claude_settings.install_automode(settings_path)
    except ValueError as exc:
        print(f"  [FAIL] autoMode rules not written to ~/.claude/settings.json ({exc})")
        return True
    print(f"  [{result.upper()}] autoMode rules in ~/.claude/settings.json" + (f" (previous settings kept at {backup})" if backup else ""))
    return False


AUTO_MEMORY_RECORD = "auto-memory.json"  # in the OliverCode home: what install set in settings.json, so uninstall takes out only that (#1686, #1859)


def _install_record() -> dict:
    """What install set in ~/.claude/settings.json: `added` True when it set autoMemoryEnabled false, `allow` the ALLOW rules it added."""
    return saved_state.read(failure_log.home_path() / AUTO_MEMORY_RECORD)  # a read makes no home


def _record_set_aside(name: str, record: dict) -> bool:
    """True, and say so, when a record install keeps is empty because it could not be read and was set aside: uninstall then leaves what install
    set in ~/.claude/settings.json, since it cannot tell that from what the owner set."""
    found = [] if record else sorted((failure_log.home_path() / "backups").glob(f"{name}.bad-*"))
    if found:
        print(f"  [KEPT] {name} could not be read and is set aside at {found[-1]}, so uninstall leaves what install set in ~/.claude/settings.json")
    return bool(found)


def _record_install(memory: bool, allow: list[str]) -> None:
    """Record what install set, so uninstall takes out only that. A rule the owner already had is never in `allow`. Say so when it set
    autoMemoryEnabled false, and how to turn it back on."""
    prev = _install_record()
    old = prev.get("allow") or []
    rules = [*old, *(a for a in allow if a not in old)]
    if not (memory or rules):
        return
    saved_state.write(saved_state.path(AUTO_MEMORY_RECORD), {"added": memory or prev.get("added") is True, "allow": rules})
    if memory:
        print("  [SET] autoMemoryEnabled false in ~/.claude/settings.json: sessions read this checkout's memory. "
              'To turn auto memory back on, set "autoMemoryEnabled": true there.')


def _auto_memory_plan(oc_root: Path, claude_dir: Path) -> bool:
    """True when install may set autoMemoryEnabled false: this checkout keeps the memory sessions read, and the settings name no
    value for it. Auto memory already written under ~/.claude/projects holds the setting back, and install says how many folders hold it."""
    if not _claude_settings.keeps_memory(oc_root):
        return False
    try:
        current = _claude_settings._read(claude_dir / "settings.json")
    except (OSError, ValueError):
        return False  # install reports an unreadable file itself
    if _claude_settings.AUTO_MEMORY in current:
        print(f"  [KEPT] autoMemoryEnabled in ~/.claude/settings.json is {json.dumps(current[_claude_settings.AUTO_MEMORY])}, so install leaves it")
        return False
    held = sum(1 for d in (claude_dir / "projects").glob("*/memory") if d.is_dir() and any(f.is_file() for f in d.rglob("*")))
    if held:
        print(f"  [HELD] autoMemoryEnabled not set in ~/.claude/settings.json: {held} folder(s) under ~/.claude/projects already hold auto memory. "
              "Set it to false there yourself to stop sessions loading it.")
        return False
    return True


def _set_auto_compact(settings_path: Path) -> None:
    """Set the auto-compact window when nothing sets one or turns auto-compaction off, or move the window install set earlier, and record
    it so uninstall takes out only that. Any other choice stays and is named; a lower window also names its fix."""
    recorded, window = auto_compact_record().get("window"), wanted_window()
    choices = compaction_choices(settings_path.parent)
    if choices and choices != [f"{AUTO_COMPACT_KEY} {recorded}"]:
        low = low_window(settings_path.parent)
        if low is not None:
            print(f"  [KEPT] {low_window_note(low)}")
        else:
            print(f"  [KEPT] auto-compaction is already set ({', '.join(choices)}), so install leaves it")
        return
    if choices and recorded == window:
        return  # the window install set is already the current one: a repeat install prints nothing and writes nothing
    _claude_settings._write(settings_path, {**_claude_settings._read(settings_path), AUTO_COMPACT_KEY: window})
    saved_state.write(saved_state.path(AUTO_COMPACT_RECORD), {"window": window, "at": time.time()})
    earlier = f", replacing {recorded} that install set earlier" if choices and recorded != window else ""
    print(f"  [SET] {AUTO_COMPACT_KEY} {window} in ~/.claude/settings.json{earlier}: a long chat is summarized near {window - COMPACT_BUFFER:,} tokens. "
          "To change it, set autoCompactWindow in olivercode.local.json, 100000 or more, and run olivercode install. A chat already running keeps the old limit, even after /clear, until Claude is quit and reopened.")


def _remove_auto_compact(settings_path: Path) -> None:
    """Take out the auto-compact window install recorded. A value changed since stays."""
    window = auto_compact_record().get("window")
    if window is None:
        _record_set_aside(AUTO_COMPACT_RECORD, {})
        return
    try:
        current = _claude_settings._read(settings_path)
    except (OSError, ValueError):
        return  # uninstall reports an unreadable file itself
    if current.get(AUTO_COMPACT_KEY) == window:
        del current[AUTO_COMPACT_KEY]
        _claude_settings._write(settings_path, current)
        print(f"  [REMOVED] {AUTO_COMPACT_KEY} {window} from ~/.claude/settings.json")


def _prior_checkout(oc_root: Path, claude_dir: Path) -> Path | None:
    """The other checkout ~/.claude/CLAUDE.md links to, or None when the link is missing, names this checkout or names a folder that is gone."""
    link = claude_dir / "CLAUDE.md"
    if not link.is_symlink():
        return None
    prior = Path(os.path.realpath(link)).parent
    return None if prior == oc_root.resolve() or not prior.is_dir() else prior


def _inherit_local_config(oc_root: Path, claude_dir: Path) -> None:
    """A checkout with no olivercode.local.json copies the one from the checkout ~/.claude/CLAUDE.md links to, when that is another checkout.
    Runs before the links move and before anything reads the config. An existing file is never overwritten."""
    dest = local_path()
    prior = _prior_checkout(oc_root, claude_dir)
    if str(dest) == os.devnull or dest.is_file() or prior is None:
        return
    source = prior / "olivercode.local.json"
    if not source.is_file():
        return
    shutil.copyfile(source, dest)
    print(f"  [COPIED] olivercode.local.json from {prior}")


MEMORY_FOLDERS = (".claude-optimization/memory", "state")


def _inherit_memory(oc_root: Path, claude_dir: Path) -> None:
    """A checkout with no memory or state folder links to the one ~/.claude/CLAUDE.md links to, else to the main checkout of the same repo, since sessions read $OC/.claude-optimization/memory and $OC/state.
    Nothing is copied, a folder the checkout already holds stays, and a first install in the main checkout links nothing."""
    sources = [s for s in (_prior_checkout(oc_root, claude_dir), placement.main_checkout(oc_root)) if s is not None]
    for name in MEMORY_FOLDERS:
        dest = oc_root / name
        source = next((s / name for s in sources if (s / name).is_dir()), None)
        if source is None or dest.exists() or dest.is_symlink():
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.symlink_to(Path(os.path.realpath(source)))
        print(f"  [LINKED] {name} to {source}")


def _work_folder() -> None:
    """Name the work folder in olivercode.local.json (workRoot, kept once set) and make it. Nothing happens with no local file in use."""
    if str(local_path()) == os.devnull:
        return
    if not setting("workRoot"):
        save_local({"workRoot": str(placement.config().work)})
    print(f"  [OK] work folder: {placement.work_dir()} (open your sessions here)")


FLEET_WORDING = "This private repo holds one person's OliverCode fleet:"  # the 2.0 fleet template's own first line


def _fleet_blocker(folder: Path, oc_root: Path) -> str | None:
    """Why the 2.0 fleet repo at FOLDER must stay, or None when it is dead: no origin, or a GitHub repo that is not found.
    Offline, a sign-in error, a limit or an origin that is not on GitHub never counts as not found."""
    here = [oc_root.resolve(), Path.cwd().resolve()]
    if folder == Path.home().resolve() or any(p.is_relative_to(folder) for p in here):
        return "it is in use here"
    if not (folder / ".git").is_dir():
        return "it is not a git repo"
    if (folder / "QUALITY_BASELINE.md").exists():
        return "it holds a quality baseline"
    git = lambda *args: subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True)  # noqa: E731
    if git("worktree", "list", "--porcelain").stdout.count("worktree ") > 1:
        return "it has linked worktrees"
    named = [v for key, value in load_local().items() if key in DEFAULTS
             for v in (value.values() if isinstance(value, dict) else value if isinstance(value, list) else [value]) if isinstance(v, str) and v[:1] in "/~"]
    if any(Path(v).expanduser().resolve() == folder for v in named):
        return "olivercode.local.json names it"
    origin = git("remote", "get-url", "origin")
    if origin.returncode:
        return None
    slug = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$", origin.stdout.strip())
    if not slug:
        return "its origin is not on GitHub, so it cannot be checked"
    seen = gh_budget.run(["repo", "view", slug[1], "--json", "name"], lane=None, refuse=True, timeout=30)
    if not seen.returncode:
        return f"{slug[1]} is live on GitHub"
    return None if "Could not resolve to a repository" in seen.stderr else "GitHub could not be checked (offline, signed out or limited)"


def _retire_fleet_repo(oc_root: Path) -> list[str]:
    """Move the private fleet repo the 2.0 setup made, whole with its git history, into the backups folder and carry its open owner-queue items over, and return one line per folder.
    It matches the folder by the template's own wording, found beside the checkout or beside the registry file olivercode.local.json names, and moves nothing doubtful. Nothing on GitHub changes.
    Install runs it before _converge_local_config drops that registry key."""
    named = load_local().get("fleetRegistry")
    folders = {oc_root.resolve().parent / "olivercode-fleet", *([Path(named).expanduser().resolve().parent] if isinstance(named, str) else [])}
    lines = []
    for folder in sorted(f for f in folders if f.is_dir()):
        claude = folder / "CLAUDE.md"
        why = None if claude.is_file() and FLEET_WORDING in claude.read_text(encoding="utf-8", errors="replace") else "its CLAUDE.md does not carry the template's wording"
        if why and folder.name != "olivercode-fleet":
            continue
        why = why or _fleet_blocker(folder, oc_root)
        if why:
            lines.append(f"[KEPT] {folder}: 2.0's fleet repo stays, because {why}")
            continue
        try:
            carried = owner_queue.carry_over(folder / "owner-queue.jsonl")
            backups = failure_log.home() / "backups"
            backups.mkdir(parents=True, exist_ok=True)
            dest = storage.unused(backups / f"{folder.name}.{time.strftime('%Y%m%d%H%M%S')}", ".")
            shutil.move(str(folder), str(dest))
        except OSError as exc:
            lines.append(f"[FAIL] {folder}: 2.0's fleet repo could not be moved ({exc.strerror or exc}); it stays")
            continue
        lines.append(f"[RETIRED] {folder}: 2.0's fleet repo is no longer used, so it moved with its git history to {dest} (GitHub is unchanged; {carried} open owner-queue item(s) carried over). "
                     f"To restore it run `mv {shlex.quote(str(dest))} {shlex.quote(str(folder))}`")
    return lines


def _converge_local_config() -> list[str]:
    """Bring olivercode.local.json in line with this version: a key the version does not read is removed and a list names each repo once.
    The file is copied to the backups folder before the first change, and it returns one line per change and warning, or none."""
    path = local_path()
    if str(path) == os.devnull or not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return [f"[FAIL] {path} is not a JSON object, so it was left as it is ({exc})"]
    if not isinstance(data, dict):
        return [f"[FAIL] {path} is not a JSON object, so it was left as it is"]
    lines = []
    for key in [k for k in data if k not in DEFAULTS]:
        del data[key]
        lines.append(f"[REMOVED] {key} in olivercode.local.json: this version reads no such key")
    for key, value in list(data.items()):
        if not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
            continue
        seen, kept = set(), []
        for item in value:
            if item.lower() not in seen:
                seen.add(item.lower())
                kept.append(item)
        if len(kept) < len(value):
            data[key] = kept
            lines.append(f"[DEDUPED] {key}: listed once (repeats: {len(value) - len(kept)})")
    if not lines:
        return []
    backups = failure_log.home() / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d%H%M%S")
    backup = storage.unused(backups / f"{path.name}.{stamp}", ".")
    shutil.copy2(path, backup)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return [*lines, f"previous olivercode.local.json kept at {backup}"]


def board_config(path: Path) -> dict | None:
    """The repo's own board config, or None. A config that is absent, still the example's, or names another owner's repo counts as
    absent, so backlog-setup writes this repo's own. A repo with no origin remote has nothing to compare, so its config stands."""
    from lib import backlog_setup
    config = backlog_setup.load_config(backlog_setup.config_path(path))
    slug = backlog_setup.origin_owner_name(path)
    if config is None or not config.get("projectId") or (slug is not None and f"{config['repoOwner']}/{config['repoName']}".lower() != f"{slug[0]}/{slug[1]}".lower()):
        return None
    return config


def board_step(repos: list[tuple[str, Path]]) -> str:
    """Install's board step: with gh signed in and holding the project scope, it runs `backlog-setup --apply` for each repo whose backlog config is absent, still the example's or another owner's, and prints the board URL.
    A repo with its own valid config is left alone; returns the line that stopped the step before any board, or "" when it ran."""
    from lib import backlog_setup, board_api
    from lib.cmd_fleet import command_backlog_setup
    from lib.health_topology import gh_ready
    problem = gh_ready()
    if problem:
        print(problem)
        return problem
    for name, path in repos:
        try:
            if board_config(path) is not None:
                continue
            if command_backlog_setup([str(path), "--apply"]) != 0:
                print(f"{name}: backlog-setup did not finish. Fix the cause, then run `olivercode backlog-setup {path} --apply`")
                continue
            config = board_config(path)
            url = board_api.project_url(board_api.read_fields(board_api.Api(), config["projectId"])["ownerType"], config["projectOwner"],
                                        config.get("projectNumber", 0)) if config else ""
        except backlog_setup.SetupError as error:
            print(f"{name}: {error}")
            continue
        rel = backlog_setup.config_path(path).relative_to(path)
        if config is None:
            print(f"{name}: the board was not confirmed. Run `olivercode backlog-setup {path}` to see why")
        else:
            print(f"{name}: board {url}, config {rel}")
    return ""


def _maintainer(oc_root: Path) -> bool:
    """The maintainer setup: this checkout is the engine on staging, a main checkout stays beside
    it for the users' view and engineBranch names staging. False at the first step that fails."""
    def git(*args):
        return subprocess.run(["git", "-C", str(oc_root), *args], capture_output=True, text=True)
    view = str(oc_root.parent / f"{oc_root.name}-main")
    if git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip() != "staging":
        steps = [("this checkout is on staging", ("checkout", "staging"))]
    else:
        steps = []
    steps.append(("a main checkout for the users' view", ("worktree", "add", view, "main")))
    for what, args in steps:
        if args[0] == "worktree" and main_checkout_exists(oc_root):
            continue  # read after the move off main, so a checkout still on main does not count
        done = git(*args)
        if done.returncode:
            print(f"  [FAIL] {what}: {(done.stderr or done.stdout).strip()}")
            return False
        print(f"  [SET] {what}")
    save_local({"engineBranch": "staging"})
    print("  [SET] engineBranch is staging")
    return True


def command_install(oc_root: Path, maintainer: bool = False) -> int:
    """Activate this checkout: symlink CLAUDE.md, the voice, the design file and every skill into ~/.claude, build the hooks, write the launcher, set the settings and jobs and set core.hooksPath.
    Never destructive: any other file or link at a target path is moved aside to `<name>.pre-olivercode` because it is usually the operator's whole ruleset (docs/SETUP.md Step 3), and `uninstall` restores it."""
    at, failed = ["python"], []  # the step in progress, and each step that failed while install went on
    code = None  # stays None when a step raises
    try:
        at[0] = "maintainer"
        code = 1 if maintainer and not _maintainer(oc_root) else _install(oc_root, at, failed)
        return code
    finally:
        step = failed[0] if failed and code is not None else at[0]
        code = 1 if code is None else code
        agent_loop.append_run_log({"check": "install", "code": code, **({"step": step} if code else {}), "at": failure_log.stamp()})


def _install(oc_root: Path, at: list[str], failed: list[str]) -> int:
    """The steps of command_install. Each names itself in at[0] as it starts, and adds its word to `failed` when it fails and install goes on."""
    from lib.cli import MIN_PYTHON, MIN_PYTHON_TEXT, PYTHON_FIX, gh_problem
    at[0] = "python"
    if sys.version_info[:2] < MIN_PYTHON:
        print(f"  [FAIL] Python is {sys.version_info[0]}.{sys.version_info[1]} and OliverCode needs {MIN_PYTHON_TEXT} or newer: {PYTHON_FIX}")
        return 1
    at[0] = "gh"
    old_gh = gh_problem()
    if old_gh:
        print(f"  [FAIL] {old_gh}")
        return 1
    at[0] = "inherit"
    claude_dir = _claude_dir()
    skills_dir = claude_dir / "skills"
    _inherit_local_config(oc_root, claude_dir)
    _inherit_memory(oc_root, claude_dir)
    first_install = _read_record(claude_dir) is None
    shipped = shipped_features(oc_root)
    features = new_features(claude_dir, shipped)  # read before this install writes the record
    print("OliverCode install — activating this checkout in ~/.claude")
    print("=" * 40)

    # A plain file sitting where a directory belongs is rare but real, and an unhandled
    # FileExistsError traceback is a poor first impression from the first command a fork
    # runs. Say what is wrong and what to do about it.
    at[0] = "claude-dir"
    for needed in (claude_dir, skills_dir):
        if needed.exists() and not needed.is_dir():
            print(f"  [FAIL] {needed} exists but is not a directory.")
            print("         Move or remove it, then re-run `olivercode install`.")
            return 1
    skills_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "agents").mkdir(exist_ok=True)
    # The hooks are built here, since a fresh clone holds only their sources (HOOK-OUTPUTS-1)
    # and this checkout's .githooks links point at the built files.
    at[0] = "hook-build"
    _repo_gates.hook_templates(oc_root)
    at[0] = "links"
    backups: list[str] = []
    moved_links = _dangling_from_install(claude_dir, oc_root)

    def _link(target: Path, source: Path, keep_own: bool = False) -> str:
        """Point target at source. Returns a one-word status. With keep_own, a file or link the user put there stays as it is."""
        if keep_own and (target.exists() or target.is_symlink()) and not (target.is_symlink() and (_is_managed_rule(target) or target.resolve() == source.resolve())):
            return "kept"
        if target.is_symlink():
            if target.resolve() == source.resolve():
                return "already"
            # A link into this checkout or the override folder is install's own, so it moves in place.
            if str(target.relative_to(claude_dir)) in moved_links or _is_managed(target, oc_root):
                target.unlink()
                target.symlink_to(source)
                return "relinked"
        if target.exists() or target.is_symlink():
            set_aside(target, backups)
            target.symlink_to(source)
            return "backed-up"
        target.symlink_to(source)
        return "linked"

    status = _link(claude_dir / "CLAUDE.md", oc_root / "CLAUDE.md")
    print(f"  [{status.upper()}] ~/.claude/CLAUDE.md")
    # CLAUDE.md imports the voice by this fixed path. A relative import from a symlinked
    # CLAUDE.md has no documented base directory, so it could silently load nothing.
    def _is_managed_rule(link: Path) -> bool:
        """True for a rules link install wrote: it points into this checkout or at the configured voice or design file."""
        target = link.resolve()
        return any(target == base or target.is_relative_to(base) for base in (oc_root.resolve(), voice_file(oc_root).resolve(), design_file(oc_root).resolve()))

    # DESIGN.md is read on visual work only, so CLAUDE.md does not import it.
    for name, source in (("VOICE.md", voice_file(oc_root)), ("DESIGN.md", design_file(oc_root))):
        print(f"  [{_link(claude_dir / name, source, keep_own=True).upper()}] ~/.claude/{name}")

    for name, rel in launchd.AGENT_LINKS.items():
        if (oc_root / rel).is_file():
            print(f"  [{_link(claude_dir / name, oc_root / rel, keep_own=True).upper()}] ~/.claude/{name}")
    linked = already = 0
    wanted = wanted_skills(oc_root)
    for name, source in wanted.items():
        result = _link(skills_dir / name, source)
        if result == "already":
            already += 1
        else:
            linked += 1
    print(f"  [OK] skills: {linked} linked, {already} already correct")
    # A skill this checkout or the override folder removed leaves a dangling link that install wrote.
    retired = sorted(p.name for p in skills_dir.iterdir() if link_state(p, oc_root / "skills" / p.name) == "broken"
                     and (Path(os.readlink(p)) == oc_root / "skills" / p.name
                          or Path(os.readlink(p)).parent == override_dir()))
    for name in retired:
        (skills_dir / name).unlink()
    if retired:
        print(f"  [REMOVED] links to skills this checkout no longer has: {', '.join(retired)}")
    at[0] = "home"
    failure_log.home().mkdir(parents=True, exist_ok=True)  # the hooks log blocked commits only where this folder exists
    at[0] = "fleet"
    for line in _retire_fleet_repo(oc_root):
        print(f"  {line}")
        if line.startswith("[FAIL]"):
            failed.append("fleet")
    at[0] = "home"
    # The local file holds only the keys this version reads, each repo once, and repo paths that exist (#1295).
    for line in _converge_local_config():
        print(f"  {line}")
        if line.startswith("[FAIL]"):
            failed.append("config")
    _work_folder()
    print(f"  [INFO] {role_line()}")
    _check_install_settings()
    expected = {k: oc_root / rel for k, rel in {**launchd.RULE_LINKS, **launchd.AGENT_LINKS}.items()}
    expected.update({f"skills/{name}": source for name, source in wanted.items()})
    written = {k: os.readlink(claude_dir / k) for k, src in expected.items()
               if (claude_dir / k).is_symlink() and (claude_dir / k).resolve() == src.resolve()}
    # no stamp yet, so an install that stops or fails below still reads as behind; the names stay, so what it brought is shown again
    _write_record(claude_dir, written, shipped=(_load_record(claude_dir) or {}).get("shipped"))

    at[0] = "launcher"
    try:
        for line in _launcher.install_launcher(oc_root, backups, set_aside):
            print(line)
    except OSError as exc:
        print(f"  [FAIL] `olivercode` could not be put on the PATH ({exc}); run `olivercode install` again once it is fixed")
        failed.append("launcher")

    # 2.0.0's install wrote this shim to call its validate_queue.py (#1315); 3.0.0 has no such
    # file, so a shim that still names it is a dead command left on the PATH and is removed.
    at[0] = "validate-queue"
    shim = Path.home() / ".local" / "bin" / "validate-queue"
    if str(oc_root.resolve() / "scripts" / "lib" / "validate_queue.py") in (_launcher._read(shim) or ""):
        shim.unlink()
        print("  [REMOVED] ~/.local/bin/validate-queue (2.0.0's helper; this checkout has no validate_queue.py to run)")

    # The Claude Code hooks are what hold the rules in every session, so install owns
    # them like the links above; claude_settings leaves the operator's own keys alone.
    at[0] = "settings"
    memory = _auto_memory_plan(oc_root, claude_dir)
    settings_path = claude_dir / "settings.json"
    lacking = _claude_settings.missing_allow(settings_path)
    try:
        result = _claude_settings.install(settings_path, auto_memory=memory)
        print(f"  [{result.upper()}] Claude Code hooks in ~/.claude/settings.json")
        _record_install(memory, [a for a in lacking if a not in _claude_settings.missing_allow(settings_path)])
        for line in check_python(_claude_settings.HOOKS_DIR, _claude_settings.SCRIPTS):
            print(f"  [FAIL] hook does not load: {line}")
    except ValueError as exc:  # invalid JSON, or a shape the merge would have to guess at
        print(f"  [FAIL] ~/.claude/settings.json could not be merged ({exc}); left as it is, hooks not installed")
        failed.append("settings")
    else:
        try:
            _set_auto_compact(settings_path)
        except ValueError as exc:  # its own message: the hooks are already in
            print(f"  [FAIL] auto-compact window not set in ~/.claude/settings.json ({exc})")
            failed.append("settings")
        at[0] = "automode"
        if _install_automode(claude_dir / "settings.json"):
            failed.append("automode")

    # A fresh clone has core.hooksPath unset, so git runs none of this checkout's own gates.
    # Set it only when unset and only in this checkout's own repo; a value the owner chose stays.
    at[0] = "git-hooks"
    own_repo = subprocess.run(["git", "-C", str(oc_root), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if _repo_gates.has_gates(oc_root) and own_repo.stdout.strip() and Path(own_repo.stdout.strip()).resolve() == oc_root.resolve():
        set_hooks = ["git", "-C", str(oc_root), "config", "core.hooksPath", ".githooks"]
        fix = shlex.join(set_hooks)
        problem = _repo_gates.gate_problem(oc_root)
        if not _repo_gates.hooks_path(oc_root):
            done = subprocess.run(set_hooks, capture_output=True).returncode == 0
            print("  [SET] core.hooksPath in the OliverCode checkout" if done
                  else f"  [WARN] could not set core.hooksPath; run `{fix}`")
        elif not problem:
            print("  [ALREADY] core.hooksPath in the OliverCode checkout")
        elif "not executable" in problem:
            print(f"  [WARN] {problem}; to fix it run `chmod +x {shlex.quote(str(oc_root / '.githooks' / 'pre-commit'))}`")
        else:
            print(f"  [WARN] {problem}; to fix it run `{fix}`")

    at[0] = "jobs"
    if not _schedule_jobs():
        failed.append("jobs")
    _retire_removed_jobs(oc_root)

    at[0] = "skill-links"
    broken = _broken_links(skills_dir)
    if broken:
        print(f"  [FAIL] broken symlinks in ~/.claude/skills/: {', '.join(broken)}")
        failed.append("skill-links")

    untouched = sorted(
        p.name for p in skills_dir.iterdir()
        if p.name and not p.name.startswith(".")
        and not (p.is_symlink() and p.exists() and (p.resolve().is_relative_to(oc_root) or _is_managed(p, oc_root)))
    )
    if untouched:
        print(f"  [KEPT] {len(untouched)} entr(y/ies) not managed by this checkout, left as-is: "
              f"{', '.join(untouched)}")

    print()
    if backups:
        print("Backed up and kept — merge these in deliberately, since they are usually")
        print("the rules you already had (docs/SETUP.md Step 3):")
        for b in backups:
            print(f"  {b}")
        print()
    print(OWNER_STEPS)
    print()
    at[0] = "board"
    # Only a maintainer's install (an engineBranch set) gives the OliverCode checkout a board. A user's repos get theirs through the adoption skill.
    if not is_maintainer():
        print('Each of your repos gets its board through "set up OliverCode" in Claude Code, or `olivercode backlog-setup DIR --apply` for each repo.')
    elif owner_terminal():
        board_step([("OliverCode", oc_root)])
    else:
        print("Board step skipped here. Run `olivercode install` in your own terminal, or `olivercode backlog-setup DIR --apply` for each repo.")
    at[0] = "closing"
    print(closing_lines())
    if features_text := new_features_text(features):
        print()
        print(features_text)
    if first_install:
        print()
        print(INTRODUCTION)
        if owner_terminal() and not _from_update():  # update's own install call never asks (#3315)
            print()
            command_repos(oc_root)
    if not failed:
        _write_record(claude_dir, written, setup_stamp(oc_root), {kind: sorted(lines) for kind, lines in shipped.items()})
    return 1 if failed else 0


def _trash_dir() -> Path:
    """The macOS Trash of the real home, resolved at call time so a test that sets HOME gets its own."""
    return Path.home() / ".Trash"


def _unset_hooks(repos: list[tuple[str, Path]]) -> tuple[list[str], bool]:
    """Unset core.hooksPath in each repo where it still names OliverCode's `.githooks`, the value sync-hooks sets.
    Any other value is the owner's and stays. Returns the lines to print and whether a unset failed."""
    lines, failed = [], False
    for name, repo in repos:
        value = subprocess.run(["git", "-C", str(repo), "config", "--get", "core.hooksPath"], capture_output=True, text=True).stdout.strip()
        ours = {".githooks", "./.githooks", str(repo / ".githooks"), str((repo / ".githooks").resolve())}
        if not value:
            lines.append(f"  [ABSENT] {name}: core.hooksPath")
        elif value not in ours:
            lines.append(f"  [KEPT] {name}: core.hooksPath is {value}, which is not OliverCode's")
        elif subprocess.run(["git", "-C", str(repo), "config", "--unset", "core.hooksPath"], capture_output=True).returncode:
            lines.append(f"  [FAIL] {name}: core.hooksPath could not be unset; run git -C {repo} config --unset core.hooksPath")
            failed = True
        else:
            lines.append(f"  [OK] {name}: core.hooksPath unset")
    return lines, failed


def command_uninstall(oc_root: Path) -> int:
    """Undo `install`: remove what it wrote in ~/.claude and nothing else, then move the OliverCode home to the Trash so it can still be restored; every other link, including one into another live checkout, stays.
    The newest `<name>.pre-olivercode` backup is moved back, the hook entries come out of settings.json by install's own rule, and `core.hooksPath` is unset only where it names `.githooks`; idempotent."""
    claude_dir = _claude_dir()
    skills_dir = claude_dir / "skills"
    root = oc_root.resolve()
    moved_links = _dangling_from_install(claude_dir, oc_root) if claude_dir.is_dir() else set()
    print("OliverCode uninstall — removing what install wrote in ~/.claude")
    print("=" * 40)

    def _points_into(link: Path, base: Path) -> bool:
        # resolve() follows a link whose target is gone as far as it can, so a skill
        # deleted from the checkout after install still reads as this checkout's.
        target = link.resolve()
        return target == base or target.is_relative_to(base)

    def _restore(path: Path) -> bool:
        backups = _backups(path)
        if backups and not (path.exists() or path.is_symlink()):
            backups[-1].rename(path)  # the newest is what sat here right before the last install
            return True
        return False

    for name, rel in launchd.RULE_LINKS.items():
        path, note = claude_dir / name, ""
        if path.is_symlink() and (_points_into(path, (root / rel).resolve()) or _points_into(path, voice_file(root).resolve())
                                  or _points_into(path, design_file(root).resolve()) or name in moved_links):
            if not path.exists():
                note = f" (it pointed at {os.readlink(path)}, which is gone)"
            path.unlink()
            status = "restored" if _restore(path) else "removed"
        elif _restore(path):
            status = "restored"
        elif path.exists() or path.is_symlink():
            status, note = "kept", " (it is not a link install wrote)"
        else:
            status = "absent"
        print(f"  [{status.upper()}] ~/.claude/{name}{note}")

    for name, rel in launchd.AGENT_LINKS.items():
        path = claude_dir / name
        if path.is_symlink() and (_points_into(path, (root / rel).resolve()) or name in moved_links):
            path.unlink()
            print(f"  [REMOVED] ~/.claude/{name}")

    removed = dangling = restored = 0
    if skills_dir.is_dir():
        for entry in sorted(skills_dir.iterdir()):
            if not entry.is_symlink():
                continue
            ours = _points_into(entry, root / "skills") or _points_into(entry, override_dir().resolve())
            moved = not ours and f"skills/{entry.name}" in moved_links
            if ours or moved:
                entry.unlink()
                removed += 1
                dangling += moved
        bases = {b.name.split(BACKUP_SUFFIX)[0] for b in skills_dir.iterdir() if BACKUP_SUFFIX in b.name}
        restored = sum(_restore(skills_dir / base) for base in sorted(bases))
    moved_note = f" ({dangling} of them dangling from a checkout that moved)" if dangling else ""
    print(f"  [OK] skills: {removed} link(s) removed{moved_note}, {restored} backup(s) restored")

    broken_settings = False
    _remove_auto_compact(claude_dir / "settings.json")  # first, so a file left with nothing but hooks is still deleted
    try:
        # The ALLOW rules install added (#1859) and whether it set autoMemoryEnabled (#1686): uninstall takes out only those.
        record = _install_record()
        _record_set_aside(AUTO_MEMORY_RECORD, record)
        result = _claude_settings.remove(claude_dir / "settings.json", oc_root, auto_memory=record.get("added") is True,
                                         allow=list(record.get("allow") or []))
        print(f"  [{result.upper()}] Claude Code hooks in ~/.claude/settings.json")
    except ValueError as exc:
        print(f"  [FAIL] ~/.claude/settings.json could not be read ({exc}); left as it is, hooks not removed")
        broken_settings = True

    jobs = remove_jobs(oc_root)
    if not jobs:
        print("  [ABSENT] launchd jobs")

    for line in _launcher.uninstall_launcher():
        print(line)

    named = [("OliverCode", oc_root), *private_repos().items()]
    seen = {repo.resolve() for _, repo in named}
    added = [(repo.name, repo) for repo in repo_repair.adopted(placement.config()) if repo.resolve() not in seen]
    hook_lines, broken_hooks = _unset_hooks(named + added)
    for line in hook_lines:
        print(line)

    leftovers = [b for name in launchd.RULE_LINKS for b in _backups(claude_dir / name)]
    leftovers += _backups(_launcher.launcher_path())
    if skills_dir.is_dir():
        leftovers += sorted(b for b in skills_dir.iterdir() if BACKUP_SUFFIX in b.name)
    (claude_dir / INSTALL_RECORD).unlink(missing_ok=True)
    print()
    if leftovers:
        print("Older backups left in place. An earlier install made each one, or something")
        print("now sits at its original path:")
        for b in leftovers:
            print(f"  {b}")
        print()
    if (claude_dir / f"skills{BACKUP_SUFFIX}").exists():
        print(f"~/.claude/skills{BACKUP_SUFFIX} is your own copy from docs/SETUP.md Step 2; uninstall leaves it.")
        print()
    print(f"Uninstall finished: {len(jobs)} scheduled job(s) removed.")
    home = failure_log.home_path()
    broken_home = False
    if (home.is_symlink() or home.exists()) and sys.platform != "darwin":
        print(f"  [KEPT] OliverCode home {home} is left in place: uninstall moves it to the Trash on a Mac only")
    elif home.is_symlink() or home.exists():
        own_skills = sorted(p.name for p in override_dir().iterdir()) if override_dir().is_dir() else []
        if own_skills:
            print(f"  [WARN] {override_dir()} holds your own skills ({', '.join(own_skills)}); they go to the Trash with the home folder")
        try:
            trashed = storage.trash(home, _trash_dir())
            print(f"OliverCode home moved to the Trash: {trashed}. Finder hides dotfiles there, so press Cmd+Shift+. in the Trash to see it")
        except OSError as exc:
            print(f"  [FAIL] {home} could not be moved to the Trash ({exc}); left as it is")
            broken_home = True
    else:
        print(f"  [ABSENT] OliverCode home {home}")
    return 1 if broken_settings or broken_hooks or broken_home else 0
