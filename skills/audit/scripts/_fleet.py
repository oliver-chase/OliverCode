"""The fleet root, the skill walk and the scan-root argument that the audit scripts share."""

import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))  # lib loads by path: this module is shared, so no caller has it on the path
try:
    from lib import gitfiles  # noqa: E402
    from lib.local_config import load_local  # noqa: E402
except ImportError:  # shortcut: a copied skill has no lib, so no git helper and no owner config; it walks the folder and reads no local file, upgrade when every audit script must run from a copy
    gitfiles = None
    load_local = lambda: {}  # noqa: E731

ROOT_ENV = "SKILL_FLEET_ROOT"
NON_SKILL_DIRS = {"docs"}
# sweep.py's kinds that are listed and never candidates: a recorded shortcut, a cutoff or refusal with no test,
# since a test is owed only where a failure does harm, and a fail-open gate, which the security gate judges.
LISTED = ("debt", "edge", "untested-refusal", "fail-open")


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


class GitError(RuntimeError):
    pass


def git(repo, *args, strict=False):
    """The output of `git -C repo ...` through gitfiles.run (sealed for a sealed repo), a byte that is not UTF-8 replaced, or "" when git fails.
    `strict` raises GitError with git's message instead: a git fault is never read as an empty result."""
    if gitfiles is None:
        if strict:
            raise GitError(f"git {args[0]} needs OliverCode's lib, which this copy of the skill lacks")
        return ""
    done = gitfiles.run(Path(repo), *args)
    if done.returncode and strict:
        raise GitError(f"git {args[0]} failed in {repo} ({done.returncode}): {done.stderr.strip()[-200:]}")
    return done.stdout if done.returncode == 0 else ""


def tracked(repo):
    """Tracked files of a git repo that exist on disk. Outside git, every file under `repo` except hidden ones."""
    root = Path(repo)
    files = gitfiles.tracked_files(root) if gitfiles else []
    if files:
        return [f for f in files if (root / f).is_file()]
    return sorted(str(p.relative_to(root)) for p in root.rglob("*")
                  if p.is_file() and not any(part.startswith(".") for part in p.relative_to(root).parts))


def scan_root(argv, default=FLEET_ROOT):
    """The first argument that is not a flag, else `default`. Call it from `main()`: an import
    must never read `sys.argv`, because a test runner's own arguments would become the root."""
    paths = [a for a in argv if not a.startswith("--")]
    return Path(paths[0]) if paths else default


def find_skills(root):
    """Every skill folder under `root`, sorted: `root` itself with a SKILL.md, a folder directly in it, or one level inside a family folder."""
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
