"""This machine's paths, kept out of every tracked file.

Where the private repos, the personal skills folder and any repo outside the sibling layout
live differs per machine. Tracked files that named them broke on every folder move,
so they live in `olivercode.local.json` at the OliverCode root (gitignored; see
`olivercode.local.example.json`) or in environment variables, which win.

An unset value means that piece is not on this machine. The commands that need it
say so once and move on; nothing guesses a location from the folder layout.
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    from lib import failure_log, gitfiles
except ImportError:  # loaded bare, with scripts/lib on the path
    import failure_log  # type: ignore[no-redef]
    import gitfiles  # type: ignore[no-redef]

OC_ROOT = Path(__file__).resolve().parent.parent.parent


def claude_dir() -> Path:
    """The operator's ~/.claude folder, resolved at call time so a test that sets HOME gets its own."""
    return Path.home() / ".claude"
LOCAL_FILE = OC_ROOT / "olivercode.local.json"
REAL_LOCAL_FILE = LOCAL_FILE

# Every key this version reads, with the default a release ships (None where the code finds its own, such as repoRoot).
# Install removes any saved key not listed here (#1295), so a key the code starts reading is listed here in the same change.
DEFAULTS: dict = {
    "addAllowRules": True, "allowOutside": [], "clearToolCaches": [], "dailyCapDollars": 100,
    "dailyRepoChanges": False,
    "designFile": None, "engineBranch": None, "fixedLimits": [], "maxBuilders": None,
    "maxHelpers": None, "neverShip": [], "organizationNames": [],
    "otherDeviceOwners": [], "otherDeviceRepos": [], "privateRepos": {}, "repoPaths": {}, "repoRoot": None, "rescuedDays": None,
    "schedules": {},
    "skillsRoot": None, "standing": [], "temporary": [], "timeZone": "local",
    "validationTurns": None, "voiceFile": None, "watchRoots": None,
}
BACKLOG_CONFIG = "docs/backlog-config.json"
LOCAL_BACKLOG_CONFIG = "docs/backlog-config.local.json"  # git-ignored: the user's own repo and Project win over the tracked file


_loaded: dict = {}  # one entry: the local file as last parsed, keyed by its path, mtime and size


def load_local() -> dict:
    """The local file's contents. OLIVERCODE_LOCAL_CONFIG names another file; the test harness
    points it at /dev/null so no test reads this machine's real repo paths."""
    path = local_path()
    if path == REAL_LOCAL_FILE and "unittest" in sys.modules and path.is_file():
        raise RuntimeError(f"a test read the real {path}; import tests/_support.py or set OLIVERCODE_LOCAL_CONFIG")
    if not path.is_file():
        return {}
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)  # parsed again only when the file changes
    if key not in _loaded:
        _loaded.clear()
        with open(path) as f:
            _loaded[key] = json.load(f)
    return copy.deepcopy(_loaded[key])


def _path(value: str | None) -> Path | None:
    return Path(value).expanduser() if value else None


def daily_repo_changes() -> bool:
    """True only when the owner set dailyRepoChanges in olivercode.local.json. The daily job repairs adopted repos only with this (#1832)."""
    return load_local().get("dailyRepoChanges") is True


def never_ship() -> list[str]:
    """The terms the owner lists under `neverShip`: the owner-identifiers gate refuses any file that holds one."""
    return [t.strip() for t in load_local().get("neverShip") or [] if isinstance(t, str) and t.strip()]


def private_repos() -> dict[str, Path]:
    """Private repos, by name: each gets the private hook variant, a hook
    check, a push and a backlog search."""
    return {name: Path(p).expanduser() for name, p in load_local().get("privateRepos", {}).items()}


def skills_root() -> Path | None:
    """The personal skills folder that health checks."""
    return _path(os.environ.get("OLIVERCODE_SKILLS_ROOT") or load_local().get("skillsRoot"))


def other_device() -> tuple[set[str], set[str]]:
    """(repo names, GitHub accounts) that belong to another of the owner's devices, lowercased.

    `otherDeviceRepos` names repos that never belong on this machine and `otherDeviceOwners` names the GitHub
    accounts or orgs whose repos stay off it. The clone guard and `health` refuse a checkout of either (#637)."""
    local = load_local()
    return ({str(n).lower() for n in local.get("otherDeviceRepos", [])},
            {str(o).lower() for o in local.get("otherDeviceOwners", [])})


def belongs_to_other_device(name: str, slug: str | None) -> bool:
    """True when a repo's folder or clone name is listed in otherDeviceRepos, or its GitHub owner in otherDeviceOwners."""
    repos, owners = other_device()
    return name.lower() in repos or bool(slug and slug.split("/")[0].lower() in owners)


def _own_file(env: str, key: str, oc_root: Path, shipped: str) -> Path:
    """The owner's own file, named by the environment variable ENV or the local KEY, when that file exists; else the SHIPPED file this checkout ships."""
    own = _path(os.environ.get(env) or load_local().get(key))
    return own if own and own.is_file() else oc_root / "docs" / shipped


def voice_file(oc_root: Path = OC_ROOT) -> Path:
    """The voice file install links as ~/.claude/VOICE.md: the owner's own file when `voiceFile` (or
    OLIVERCODE_VOICE_FILE) names one that exists, else the neutral voice this checkout ships."""
    return _own_file("OLIVERCODE_VOICE_FILE", "voiceFile", oc_root, "VOICE.md")


def design_file(oc_root: Path = OC_ROOT) -> Path:
    """The design file install links as ~/.claude/DESIGN.md: the user's own file when `designFile` (or
    OLIVERCODE_DESIGN_FILE) names one that exists, else the design standard this checkout ships (#719)."""
    return _own_file("OLIVERCODE_DESIGN_FILE", "designFile", oc_root, "DESIGN.md")


def local_path() -> Path:
    """The file load_local reads: OLIVERCODE_LOCAL_CONFIG when set, else olivercode.local.json."""
    return Path(os.environ["OLIVERCODE_LOCAL_CONFIG"]) if "OLIVERCODE_LOCAL_CONFIG" in os.environ else LOCAL_FILE


def save_local(updates: dict) -> None:
    """Merge `updates` into the local file and keep every other key. Refuses /dev/null, which means no file."""
    path = local_path()
    if str(path) == os.devnull:
        raise RuntimeError("no local config file in use (OLIVERCODE_LOCAL_CONFIG is /dev/null)")
    data = json.loads(path.read_text()) if path.is_file() else {}
    data.update(updates)
    failure_log.write_private(path, json.dumps(data, indent=2) + "\n")


def settings() -> dict:
    """Every setting: the shipped DEFAULTS with the user's saved values on top, so only a missing key takes a default."""
    return {**DEFAULTS, **load_local()}


def setting(key: str):
    """One setting: the user's saved value, else the default a release ships, else None."""
    return settings().get(key)


def is_maintainer() -> bool:
    """True when this install's settings name an engineBranch: the one test of who may change, test and file faults in OliverCode."""
    return bool(setting("engineBranch"))


STANDING_ACTIONS = ("keep-newest-3-and-7-days",)


def standing(kind: str) -> dict | None:
    """The owner's standing rule for a kind of queue line ({"kind", "action", "date"}), or None. It is read from this machine's
    local settings, so setting one leaves the checkout clean (#2008, #2156)."""
    rules = setting("standing")
    return next((r for r in rules if isinstance(r, dict) and r.get("kind") == kind), None) if isinstance(rules, list) else None


def add_standing(kind: str, action: str, date: str) -> None:
    """Save the rule in this machine's local settings, replacing an earlier rule of the kind.
    Ending a rule is editing that section by hand."""
    if action not in STANDING_ACTIONS:
        raise ValueError(f"a standing action is one of {', '.join(STANDING_ACTIONS)}")
    rules = setting("standing")
    kept = [r for r in rules if isinstance(r, dict) and r.get("kind") != kind] if isinstance(rules, list) else []
    save_local({"standing": kept + [{"kind": kind, "action": action, "date": date}]})


def temporary() -> list[dict]:
    """The recorded temporary changes, each {"change", "undo", "until"}: what was changed, the shell
    command that undoes it, and a date (YYYY-MM-DD) to pass or an issue (owner/repo#N) to close."""
    saved = setting("temporary")
    return [r for r in saved if isinstance(r, dict)] if isinstance(saved, list) else []


def add_allow_rules() -> bool:
    """False only when the owner saved addAllowRules as false, so install keeps the session allow rules out (#1704). Any other value adds them."""
    return setting("addAllowRules") is not False


def default_builders() -> int:
    """The builder limit with no saved value: half the cores or the memory in GB less 4, whichever is smaller, never below 1, and the drain caps it at 4 (max_builders).
    A builder session holds 150 to 350 MB and mostly waits on the model, and 4 GB stays free for the system and the one validation run (#1055)."""
    cores = os.cpu_count() or 1
    try:
        mem_gb = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // 2**30
    except (ValueError, OSError, AttributeError):  # a platform without sysconf gets the 8 GB this default was measured on
        mem_gb = 8
    return max(1, min(cores // 2, mem_gb - 4))


def max_builders() -> int:
    """The builder limit a drain starts from: maxBuilders in the local file, else 4 at most."""
    saved = setting("maxBuilders")
    if isinstance(saved, int) and not isinstance(saved, bool) and saved >= 1:
        return saved
    return min(default_builders(), 4)


def max_helpers() -> int:
    """How many helpers one chat runs at once: maxHelpers in the local file, else 1 (#1751)."""
    saved = setting("maxHelpers")
    return saved if isinstance(saved, int) and not isinstance(saved, bool) and saved >= 1 else 1


def audit_reader_limit() -> int:
    """Max readers for this audit: AUDIT_READER_LIMIT env var, else maxHelpers."""
    env_limit = os.environ.get("AUDIT_READER_LIMIT")
    if env_limit:
        try:
            limit = int(env_limit)
            if limit >= 1:
                return limit
        except (ValueError, TypeError):
            pass
    return max_helpers()


def daily_cap() -> float:
    """The day's spend in US dollars at API prices past which a chat is warned: dailyCapDollars in the local file, else the shipped default (#1815)."""
    saved = setting("dailyCapDollars")
    return saved if isinstance(saved, (int, float)) and not isinstance(saved, bool) and saved >= 0 else DEFAULTS["dailyCapDollars"]


_zones: dict = {}  # one entry: the zone of the local file as it was when last read, keyed by its path, mtime and size


def zone():
    """The owner's timeZone for datetime.astimezone: the named zone, this computer's zone when none is set or the database does not hold it (#1386).
    The value "local" gives None, which astimezone reads as this computer's own zone (#1486). The local file is read again only when it changes, so a loop
    of local_time calls reads it once."""
    path = local_path()
    try:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        key = (str(path), None, None)
    if key not in _zones:
        _zones.clear()
        name = str(setting("timeZone") or DEFAULTS["timeZone"])
        try:
            _zones[key] = None if name == "local" else ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            _zones[key] = None
    return _zones[key]


def local_time(at, spec: str = "%H:%M %Z") -> str:
    """AT, a Unix stamp or a datetime, formatted with SPEC in the owner's timeZone (see zone). The default SPEC ends in the zone's abbreviation, such as EST."""
    dt = at if isinstance(at, datetime) else datetime.fromtimestamp(float(at), timezone.utc)
    return f"{dt.astimezone(zone()):{spec}}"


def _overlay(base: dict, top: dict) -> dict:
    """base with top's values on top, merging nested objects key by key."""
    out = dict(base)
    for key, value in top.items():
        out[key] = _overlay(out[key], value) if isinstance(value, dict) and isinstance(out.get(key), dict) else value
    return out


def has_backlog_config(repo: Path) -> bool:
    """True when the repo holds the tracked backlog config or the user's own local one."""
    return (Path(repo) / BACKLOG_CONFIG).is_file() or (Path(repo) / LOCAL_BACKLOG_CONFIG).is_file()


def backlog_config(repo: Path) -> dict:
    """The repo's backlog config: the tracked docs/backlog-config.json with the git-ignored
    docs/backlog-config.local.json on top, so a user who cannot push names their own repo and Project
    without editing a tracked file. Raises OSError or ValueError as reading one file would."""
    tracked, local = Path(repo) / BACKLOG_CONFIG, Path(repo) / LOCAL_BACKLOG_CONFIG
    base, branch = None, setting("engineBranch")
    if branch:  # OliverCode's own settings come from the engine branch's copy
        from lib import repo_state  # lazy: repo_state must not load while local_config loads
        found = repo_state.origin(repo, timeout=30, any_host=True) or ""
        mine = repo_state.origin(OC_ROOT, timeout=30, any_host=True) or ""
        if found and found.lower() == mine.lower():
            shown = gitfiles.out(OC_ROOT, "show", f"{branch}:{BACKLOG_CONFIG}", timeout=30)
            base = json.loads(shown) if shown else None
    if base is None:
        has_tracked = tracked.is_file() or not local.is_file()
        base = json.loads(tracked.read_text(encoding="utf-8")) if has_tracked else {}
    if local.is_file():
        base = _overlay(base, json.loads(local.read_text(encoding="utf-8")))
    return base


# --- the `olivercode` command on the PATH (#777): launcher.py writes it, health reads it ---

FIX = "run `olivercode install`"
FROM_UPDATE_ENV = "OLIVERCODE_FROM_UPDATE"  # update sets it for the hook sync it starts



def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


LAUNCHER_NAME = "olivercode"
BLOCK_START = "# >>> olivercode PATH >>>"
BLOCK_END = "# <<< olivercode PATH <<<"
BLOCK = f'{BLOCK_START}\ncase ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) export PATH="$HOME/.local/bin:$PATH" ;; esac\n{BLOCK_END}\n'


def launcher_path() -> Path:
    return Path.home() / ".local" / "bin" / LAUNCHER_NAME


def launcher_target(oc_root: Path) -> Path:
    return Path(oc_root).resolve() / "scripts" / "olivercode"


def profile_files() -> list[Path]:
    """The startup files a new zsh or bash shell reads, login or not: .zshenv covers every zsh, .bashrc a non-login bash,
    and the first bash login file that exists (or .bash_profile) a login bash."""
    home = Path.home()
    login = next((home / n for n in (".bash_profile", ".bash_login", ".profile") if (home / n).exists()), home / ".bash_profile")
    return [home / ".zshenv", home / ".bashrc", login]


def _local_bin_on_path() -> bool:
    here = str(Path.home() / ".local" / "bin")
    return here in os.environ.get("PATH", "").split(os.pathsep)


def _has_block(path: Path) -> bool:
    return BLOCK_START in (_read(path) or "")


def _strip_block(text: str) -> str:
    start = text.find(BLOCK_START)
    end = text.find(BLOCK_END, start)
    if start < 0 or end < 0:
        return text
    return text[:start] + text[end + len(BLOCK_END):].lstrip("\n")


def _has_own_line(path: Path) -> bool:
    """True when a line outside the OliverCode block puts ~/.local/bin on PATH (#1606).
    shortcut: reads one-line PATH assignments, so a folder added by a sourced file or through a variable is missed; read more forms when a user reports one."""
    folder = rf"(?:\$HOME|\$\{{HOME\}}|~|{re.escape(str(Path.home()))})/\.local/bin/?(?=[\"':\s;)]|$)"
    return bool(re.search(rf"^[^#\n]*\b(?:PATH|path)\+?=[^#;\n]*{folder}", _strip_block(_read(path) or ""), re.M))


def _needs() -> tuple[bool, bool]:
    """(bash, zsh): the shells that need the PATH block, the login shell's own or both."""
    shell = Path(os.environ.get("SHELL", "")).name
    return shell != "zsh", shell != "bash"


def launcher_problem(oc_root: Path) -> str | None:
    """Why `olivercode` would not run from a new shell, or None. Needs the link to this checkout, and ~/.local/bin on the
    PATH now, through the person's own line in any zsh or bash startup file, or through the profile block in one of each."""
    path = launcher_path()
    if not path.is_symlink() or Path(os.readlink(path)) != launcher_target(oc_root):
        return f"`olivercode` is not linked to this checkout at {path}, so a new shell will not find it. {FIX.capitalize()}"
    if not _local_bin_on_path():
        zsh, *bash = profile_files()
        startup = [zsh, *(Path.home() / n for n in (".zprofile", ".zshrc", ".zlogin")), *bash]
        need_bash, need_zsh = _needs()
        blocks = (not need_zsh or _has_block(zsh)) and (not need_bash or any(map(_has_block, bash)))
        if not (any(map(_has_own_line, startup)) or blocks):
            return f"{path.parent} is not on the PATH of a new shell, so `olivercode` is not found. {FIX.capitalize()}"
    return None
