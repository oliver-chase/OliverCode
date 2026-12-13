"""Done means live: the installed OliverCode checkout holds a story's commits and what they change is loaded.

complete_story.py calls live_check before it closes an OliverCode story.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
from lib import claude_settings, gitfiles  # noqa: E402
from lib import launchd  # noqa: E402
from lib import main_checkout  # noqa: E402


LABEL_CONST = re.compile(r"""^\s*(\w+)\s*=\s*["'](com\.olivercode\.[\w.-]+)["']""", re.M)
DEFINES = re.compile(r"""launchd\.job\(\s*([\w"'.-]+)|launchd\.schedule\(\s*[^,()]+,\s*([\w"'.-]+)"""
                     r"""|["']Label["']\s*:\s*([\w"'.-]+)|<key>Label</key>\s*<string>([\w.-]+)</string>""")


def job_labels(text):
    """The com.olivercode.* labels a file defines or schedules: the label of each launchd.job or launchd.schedule
    call, plist "Label" key, or LaunchAgent <key>Label</key>, read literally or through a NAME = "label" constant.
    A label that only appears as data, such as an entry in the feature register, is not a job this file runs."""
    consts = dict(LABEL_CONST.findall(text))
    found = set()
    for groups in DEFINES.findall(text):
        arg = next(g for g in groups if g).strip("\"'")
        label = consts.get(arg, arg)
        if label.startswith("com.olivercode."):
            found.add(label)
    return found


def is_olivercode(root):
    return (Path(root) / "scripts" / "olivercode").is_file() and (Path(root) / "docs" / "RULES.md").is_file()


def installed_root():
    """$OC, the checkout ~/.claude/CLAUDE.md links to, or None when install has not linked one."""
    link = Path.home() / ".claude" / "CLAUDE.md"
    try:
        return Path(os.path.realpath(link)).parent if link.is_symlink() else None
    except OSError:
        return None


def patch_landed(root, branch, commit):
    """True when `branch` holds a commit with `commit`'s patch ID: a rewritten commit has a new ID but the same patch, which `git cherry` marks "-"."""
    return gitfiles.run(root or ".", "cherry", branch, commit, f"{commit}^").stdout.startswith("-")


def _missing(oc, commits):
    return [c for c in commits if gitfiles.run(oc, "merge-base", "--is-ancestor", c, "HEAD").returncode != 0
            and not patch_landed(oc, "HEAD", c)]


def run_update(oc):
    subprocess.run([sys.executable, str(Path(oc) / "scripts" / "olivercode"), "update"], capture_output=True, text=True)


def job_scheduled(label):
    """True when the owner turned the job on: its plist is in ~/Library/LaunchAgents."""
    return (launchd.agents_dir() / f"{label}.plist").is_file()


def live_check(commits, oc, update=run_update, loaded=launchd.loaded, settings=None, scheduled=job_scheduled):
    """(reason, proof): reason is None when the installed checkout `oc` holds `commits` and what they change is loaded.

    An installed checkout that is behind is updated once with `olivercode update`, then checked again. Proof names the
    installed commit, plus each hook entry or launchd job label the commits touch that is confirmed active."""
    if oc is None or not is_olivercode(oc):
        return "the installed OliverCode checkout ($OC) was not found; run `olivercode install` from it", None
    ahead = main_checkout.ahead_refusal(Path(oc)) or main_checkout.stale_refusal(Path(oc))  # an ahead checkout is refused before any update runs, so nothing changes
    if ahead:
        return ahead, None
    missing = _missing(oc, commits)
    if missing:
        update(oc)
        missing = _missing(oc, commits)
    if missing:
        return (f"the installed checkout at {oc} lacks {missing[0][:10]} even after `olivercode update`; "
                "run `olivercode update` there and fix what it reports"), None
    head = gitfiles.run(oc, "rev-parse", "--short", "HEAD").stdout.strip()
    proof = [f"installed checkout {head} holds {', '.join(c[:10] for c in commits)}"]
    files = {f for c in commits for f in gitfiles.run(oc, "diff-tree", "--no-commit-id", "--name-only", "-r", c).stdout.split()}
    settings = settings or Path.home() / ".claude" / "settings.json"
    managed = {script for _, _, script in claude_settings.MANAGED}
    changed = {Path(f).name for f in files if f.startswith("scripts/hooks/")} & managed
    if "scripts/lib/claude_settings.py" in files:
        changed = managed
    if changed:
        lacking = set(claude_settings.missing(settings, Path(oc) / "scripts" / "hooks"))
        if changed & lacking:
            return f"the hook entry for {', '.join(sorted(changed & lacking))} is not in {settings}; run `olivercode install`", None
        # one script may have an entry on more than one event, and the proof names each
        proof += [f"hook entry {event} {s} is in settings.json"
                  for event, _, s in sorted(claude_settings.MANAGED, key=lambda m: m[2]) if s in changed]
    labels = set()
    for f in files:
        if Path(f).name.startswith("test_") or "/tests/" in f"/{f}":
            continue  # a test builds fake jobs; it does not run one
        try:
            labels |= job_labels((Path(oc) / f).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    for label in sorted(labels):
        if not scheduled(label):
            continue  # a job this machine never scheduled is not one it runs
        if not loaded(label):
            return f"launchd job {label} is not loaded; run `olivercode install`", None
        proof.append(f"launchd job {label} is loaded")
    return None, "Live: " + "; ".join(proof) + "."
