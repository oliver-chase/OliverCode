"""The fleet root, the skill walk and the scan-root argument that the audit scripts share."""

import json
import os
import re
import subprocess
from pathlib import Path

ROOT_ENV = "SKILL_FLEET_ROOT"
NON_SKILL_DIRS = {"docs"}
# sweep.py's kinds that are listed and never candidates: a recorded shortcut, and a cutoff or refusal with no test,
# since a test is owed only where a failure does harm.
LISTED = ("debt", "edge", "untested-refusal")


def fleet_root():
    """The folder that holds the skills: `$SKILL_FLEET_ROOT` when set, else the skills folder
    this skill sits in, two folders above `scripts/`."""
    return Path(os.environ[ROOT_ENV]).expanduser() if os.environ.get(ROOT_ENV) else Path(__file__).resolve().parents[2]


FLEET_ROOT = fleet_root()
BACKLOG_SKILL = Path(__file__).resolve().parents[2] / "backlog"  # beside this audit, whatever SKILL_FLEET_ROOT scans
ACCEPTED_FILE = "docs/AUDIT-ACCEPTED.md"
# One `Accepted: <kind> <where> - <reason>` row; a quoted where may hold a space. A row with no reason after the dash does not count.
ACCEPTED = re.compile(r"^Accepted:[ \t]*(\S+)[ \t]+(\"[^\"]*\"|\S+)[ \t]+-[ \t]*\S", re.M)
TEST =re.compile(r"(^|/)tests?/|(^|/)test_[^/]*$|_test\.[^/]*$|\.(?:test|spec)\.[^/]*$")


def is_test(rel):
    """Whether a repo-relative path is a test file."""
    return bool(TEST.search(rel))


def load_local():
    """The settings file's contents, or {} when it is missing or unreadable. The file is `$OLIVERCODE_LOCAL_CONFIG` when
    set, else `olivercode.local.json` at the root of the git repo this skill sits in, else in the working folder."""
    if os.environ.get("OLIVERCODE_LOCAL_CONFIG"):
        path = Path(os.environ["OLIVERCODE_LOCAL_CONFIG"]).expanduser()
    else:
        here = Path(__file__).resolve()
        path = next((d for d in here.parents if (d / ".git").exists()), Path.cwd()) / "olivercode.local.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def validation_command(repo):
    """The repo's own validation as a shell command, or None when it has none: scripts/validate.sh, then the `npm run NAME`
    that its CLAUDE.md names and package.json defines, then its validate or check script. A copy of scripts/lib/agent_loop.py's
    validation_command, kept because this skill runs alone in any fleet, where OliverCode's lib may be absent, and because
    fleet_check and done_check run it through a shell as a string. test_fleet holds the two equal."""
    repo = Path(repo)
    if (repo / "scripts/validate.sh").is_file():
        return "bash scripts/validate.sh"
    try:
        scripts = json.loads((repo / "package.json").read_text(encoding="utf-8")).get("scripts", {})
    except (OSError, ValueError, AttributeError):
        return None
    try:
        text = (repo / "CLAUDE.md").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        text = ""
    for name in re.findall(r"npm run ([\w:.-]+)", text):
        if name in scripts:
            return f"npm run {name}"
    for name in ("validate", "check"):
        if name in scripts:
            return f"npm run {name}"
    return None


def read(repo, rel):
    """A repo file's text, or "" when it cannot be read as UTF-8."""
    try:
        return (Path(repo) / rel).read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return ""


def quoted(path):
    """The path in double quotes when it holds a space, so a printed row reads as one field."""
    return f'"{path}"' if any(c.isspace() for c in path) else path


def accepted(repo):
    """{(kind, where)} of the accepted rows in the repo's accepted-rows file: the findings the owner decided to keep."""
    return {(k, w.strip('"')) for k, w in ACCEPTED.findall(read(repo, ACCEPTED_FILE))}


def git(repo, *args):
    """The output of `git -C repo ...`, a byte that is not UTF-8 replaced, or "" when git fails."""
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, errors="replace")
    return done.stdout if done.returncode == 0 else ""


def tracked(repo):
    """Tracked files of a git repo that exist on disk. Outside git, every file under `repo` except hidden ones."""
    done = subprocess.run(["git", "-C", str(repo), "ls-files", "-z"], capture_output=True, text=True, errors="replace")
    if done.returncode:
        root = Path(repo)
        return sorted(str(p.relative_to(root)) for p in root.rglob("*")
                      if p.is_file() and not any(part.startswith(".") for part in p.relative_to(root).parts))
    return [f for f in done.stdout.split("\0") if f and (Path(repo) / f).is_file()]


def scan_root(argv, default=FLEET_ROOT):
    """The first argument that is not a flag, else `default`. Call it from `main()`: an import
    must never read `sys.argv`, because a test runner's own arguments would become the root."""
    paths = [a for a in argv if not a.startswith("--")]
    return Path(paths[0]) if paths else default


def find_skills(root):
    """Every skill folder under `root`, sorted: `root` itself when it holds a SKILL.md, a folder
    directly in it, or a folder one level inside a family folder. Nothing deeper counts, so a
    skill's own sub-folders never read as skills."""
    root = Path(root)
    if (root / "SKILL.md").is_file():
        return [root]
    skills = []
    for family in sorted(root.iterdir()) if root.is_dir() else []:
        if not family.is_dir() or family.name in NON_SKILL_DIRS or family.name.startswith("."):
            continue
        if (family / "SKILL.md").is_file():
            skills.append(family)
            continue
        skills += [d for d in sorted(family.iterdir())
                   if d.is_dir() and not d.name.startswith(".") and (d / "SKILL.md").is_file()]
    return skills


def description_text(skill_md_text):
    """The frontmatter `description`, whether it is a quoted line or a folded block. The one parser for it."""
    m = re.search(r"^description:\s*(.*?)(?=^\w[\w-]*:|^---)", skill_md_text, re.S | re.M)
    return m.group(1).strip() if m else ""


def description_words(skill_md_text):
    """Words in the frontmatter `description`."""
    return len(description_text(skill_md_text).lstrip(">|-").split())
