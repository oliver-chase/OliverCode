"""This machine's paths, kept out of every tracked file in `olivercode.local.json` at the OliverCode root (gitignored; see `olivercode.local.example.json`) or in environment variables, which win.
An unset value means that piece is not on this machine: the commands that need it say so once and move on, and nothing guesses a location from the folder layout."""

from __future__ import annotations

import copy
import json
import os
import subprocess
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
    "addAllowRules": True, "allowOutside": [], "autoCompactWindow": 250_000, "clearToolCaches": [], "contrastComments": False, "dailyCapDollars": 100,
    "dailyRepoChanges": False,
    "designFile": None, "engineBranch": None, "excludedRepos": [], "fixedLimits": [], "handoffSummaries": 5, "includedRepos": [],
    "maxBuilders": None,
    "maxHelpers": None, "neverShip": [], "notifications": True, "organizationNames": [],
    "otherDeviceOwners": [], "otherDeviceRepos": [], "privateRepos": {}, "repairIncluded": False,
    "repoRoot": None, "rescuedDays": None,
    "scanOutside": [],
    "skillsRoot": None, "sonnetSubagents": False, "statusBand": True, "timeZone": "local",
    "validationTurns": None, "voiceFile": None, "watchRoots": [], "workRoot": None,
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


def included_repos() -> list[str]:
    """The repo names the owner included with `olivercode repos`: includedRepos in the local file."""
    return [str(n) for n in load_local().get("includedRepos", []) if isinstance(n, str)]


def excluded_repos() -> list[str]:
    """The repo names the owner excluded with `olivercode repos`: excludedRepos in the local file."""
    return [str(n) for n in load_local().get("excludedRepos", []) if isinstance(n, str)]


def skills_root() -> Path | None:
    """The personal skills folder that health checks."""
    return _path(os.environ.get("OLIVERCODE_SKILLS_ROOT") or load_local().get("skillsRoot"))


def other_device() -> tuple[set[str], set[str]]:
    """(repo names, GitHub accounts) that belong to another of the owner's devices, lowercased: `otherDeviceRepos` never belong on this machine and `otherDeviceOwners` names accounts or orgs whose repos stay off it.
    The clone guard and `health` refuse a checkout of either (#637)."""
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


def add_allow_rules() -> bool:
    """False only when the owner saved addAllowRules as false, so install keeps the session allow rules out (#1704). Any other value adds them."""
    return setting("addAllowRules") is not False


def notifications() -> bool:
    """False only when the owner saved notifications as false, so a drain's notice sends nothing (#3343). On by default."""
    return setting("notifications") is not False


def status_band() -> bool:
    """False only when the owner saved statusBand as false, so install and update leave the status band's mod out of CLAUDE_CODE_PLUGIN_DIRS (#3343). On by default."""
    return setting("statusBand") is not False


def default_builders() -> int:
    """The builder limit with no saved value: half the cores or the memory in GB less 4, whichever is smaller, never below 1, and the drain caps it at 4 (max_builders).
    A builder session holds 150 to 350 MB and mostly waits on the model, and 4 GB stays free for the system and the one validation run (#1055)."""
    cores = os.cpu_count() or 1
    try:
        mem_gb = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // 2**30
    except (ValueError, OSError, AttributeError):  # a platform without sysconf gets the 8 GB this default was measured on
        mem_gb = 8
    return max(1, min(cores // 2, mem_gb - 4))


def whole_number(saved) -> int | None:
    """SAVED when it is a whole number from 1, else None (a bool, 0 or a word is none)."""
    return saved if isinstance(saved, int) and not isinstance(saved, bool) and saved >= 1 else None


def max_builders() -> int:
    """The builder limit a drain starts from: maxBuilders in the local file, else 4 at most."""
    return whole_number(setting("maxBuilders")) or min(default_builders(), 4)


def max_helpers() -> int:
    """How many helpers one chat runs at once: maxHelpers in the local file, else 1 (#1751)."""
    return whole_number(setting("maxHelpers")) or 1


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
    """The owner's timeZone for datetime.astimezone: the named zone, this computer's zone when none is set or the database does not hold it (#1386); the value "local" gives None, which astimezone reads as this computer's own zone (#1486).
    The local file is read again only when it changes, so a loop of local_time calls reads it once."""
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
    """The repo's backlog config: the tracked docs/backlog-config.json with the git-ignored docs/backlog-config.local.json on top, so a user who cannot push names their own repo and Project without editing a tracked file.
    Raises OSError or ValueError as reading one file would."""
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


def main_checkout_config(cwd) -> Path | None:
    """The docs/backlog-config.json of the main checkout of CWD's repo, None when it has none. A repo that keeps the file out of git has it only there."""
    common = gitfiles.run(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    found = Path(common.stdout.strip()).parent / BACKLOG_CONFIG if common.returncode == 0 else None
    return found if found and found.is_file() else None


FROM_UPDATE_ENV = "OLIVERCODE_FROM_UPDATE"  # update sets it for the install and hook sync it starts


def _parent_command() -> str:
    """This process's parent's command line, from `ps`; "" where it cannot be read."""
    try:
        return subprocess.run(["ps", "-o", "args=", "-p", str(os.getppid())],
                               capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def from_update() -> bool:
    """True when this process is update's own install or sync-hooks call: OLIVERCODE_FROM_UPDATE is set, or the parent
    process ran `scripts/olivercode update` (2.0.0's update set no variable, so its own call is read the same way, #3348)."""
    if os.environ.get(FROM_UPDATE_ENV):
        return True
    words = _parent_command().split()
    return len(words) >= 2 and words[-1] == "update" and words[-2].endswith("scripts/olivercode")
