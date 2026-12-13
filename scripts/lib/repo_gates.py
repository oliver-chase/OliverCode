"""Whether git will actually run a repo's commit gates.

A repo that ships `.githooks/pre-commit` is only protected while `core.hooksPath` points
at a directory holding an executable `pre-commit`. When it does not, git runs no hooks
and says nothing, so a commit with a secret in it goes straight through. The Claude Code
hooks in scripts/hooks call this at session start and before every `git commit`, so
the fail-open is caught in the session that would commit, in any repo, registered or not.

Standard library only: these checks run inside a hook on every Bash call, but shipped_hook, which reads the history, runs only in adopt and maintenance.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
try:
    from lib import gitfiles
except ImportError:  # loaded bare, with scripts/lib on the path
    import gitfiles


HOOK_FILES = ("pre-commit", "pre-commit-private", "pre-push", "commit-msg")  # every hook file a sync can write or delete


def live_hook(private_only: bool) -> str:
    """The template a repo's live pre-commit is copied from: the one without the PII scan only for a repo that is private only."""
    return "pre-commit-private" if private_only else "pre-commit"


def private_only_reason(root: Path) -> str:
    """The reason HEAD's docs/PII-GATE.json gives under "privateOnly", or "" when the repo is tagged PII free, as every repo is by default.
    A tag with no reason is no tag. HEAD is read so a commit that adds the tag does not apply it to itself."""
    shown = gitfiles.run(root, "show", "HEAD:docs/PII-GATE.json")
    try:
        reason = json.loads(shown.stdout).get("privateOnly") if shown.returncode == 0 else ""
    except (ValueError, AttributeError):
        return ""
    return reason.strip() if isinstance(reason, str) else ""


def hook_templates(oc_root: Path) -> Path:
    """core/templates/project with its hooks freshly built. The built hooks are untracked
    (HOOK-OUTPUTS-1), so every reader builds them first. A checkout with no builder is used as it is."""
    builder = oc_root / "scripts" / "build-hooks.py"
    if builder.is_file():
        built = subprocess.run([sys.executable, str(builder)], capture_output=True, text=True)
        if built.returncode:
            reason = ((built.stderr or built.stdout).strip().splitlines() or ["no output"])[-1]
            print(f"hook build failed ({reason}); using the templates as they are", file=sys.stderr)
    return oc_root / "core" / "templates" / "project"


def shipped_hook(oc_root: Path, copy: Path) -> bool:
    """True when COPY is byte for byte a hook an OliverCode commit shipped: a tracked template, or the build of that commit's hook sources
    (HOOK-OUTPUTS-1), newest first. A history git cannot read holds none (#1785)."""
    if any(gitfiles.shipped(oc_root, f"core/templates/project/{name}", copy) for name in HOOK_FILES):
        return True
    text, sources = copy.read_bytes(), ("core/hooks", "scripts/build-hooks.py")
    if not _BUILT.search(text.decode("utf-8", errors="replace")):
        return False  # no build holds it, so the history is not rebuilt
    # shortcut: the 20 newest hook-source commits are rebuilt (about 0.9s, not 3.2s), so a copy an older commit shipped reads as hand-made and is kept, upgrade when an adopted repo holds a hook from an older commit.
    for commit in gitfiles.out(oc_root, "log", "-n", "20", "--format=%H", "--", *sources, timeout=60).split():
        with tempfile.TemporaryDirectory() as folder:
            built = Path(folder) / "core" / "templates" / "project"
            built.mkdir(parents=True)
            (Path(folder) / ".githooks").mkdir()  # older builders also write OliverCode's own hook there
            archive = gitfiles.run(oc_root, "archive", commit, "--", *sources, timeout=60, text=False)
            if archive.returncode or subprocess.run(["tar", "-xf", "-", "-C", folder], input=archive.stdout, capture_output=True).returncode:
                continue
            subprocess.run([sys.executable, str(Path(folder) / sources[1])], capture_output=True, timeout=60)
            if any((built / name).is_file() and (built / name).read_bytes() == text for name in HOOK_FILES):
                return True
    return False


def repo_root(path: Path) -> Path | None:
    top = gitfiles.out(path, "rev-parse", "--show-toplevel", timeout=5).strip()
    return Path(top) if top else None


def hooks_path(root: Path) -> str:
    return gitfiles.out(root, "config", "--get", "core.hooksPath", timeout=5).strip()


def has_gates(root: Path) -> bool:
    """The repo ships its own commit gates."""
    # lexists: a dangling link is a gate that is broken, which gate_problem names, and no gate at all would hide it.
    hook = root / ".githooks" / "pre-commit"
    return os.path.lexists(hook)


def fix_command(root: Path) -> str:
    """The command that makes git run this checkout's gates. A linked worktree needs its own setting, which plain `git config` does not give it (#786)."""
    if (root / ".git").is_file():
        return f'olivercode worktree fix "{root}"'
    return f'git -C "{root}" config core.hooksPath .githooks'


def gate_problem(root: Path) -> str:
    """Why git would skip this repo's gates, or "" when they run. Only for a repo with gates."""
    configured = hooks_path(root)
    if not configured:
        return "core.hooksPath is unset, so git runs none of this repo's commit gates"
    hooks_dir = Path(configured).expanduser()
    if hooks_dir.is_absolute() and has_gates(root):
        # Absolute works in the main checkout but sends every worktree to this checkout's hooks, where commit_guard refuses its commits.
        return f"core.hooksPath is the absolute path {configured}; set it to the relative .githooks so every worktree runs its own gates"
    if not hooks_dir.is_absolute():
        hooks_dir = root / hooks_dir
    if hooks_dir.resolve() != (root / ".githooks").resolve():
        # Any other folder with an executable pre-commit, such as .git/hooks or a global
        # hooks path, passes git's check while the repo's own gates never run.
        return f"core.hooksPath points at {configured}, so this repo's .githooks gates never run"
    if not hooks_dir.is_dir():
        return f"core.hooksPath points at {hooks_dir}, which does not exist, so git runs no hooks"
    live = hooks_dir / "pre-commit"
    if not live.is_file():
        return f"{hooks_dir} holds no pre-commit file, so git runs no hooks"
    if not os.access(live, os.X_OK):
        return f"{live} is not executable, so git skips it"
    return ""


# The first lines of a hook the shared source built, in this release and the older ones.
_BUILT = re.compile(r"^# Generated (from a shared hook source|by the repo's hook generator|by OliverCode's scripts/build-hooks\.py)", re.M)
_GATE_NAME = re.compile(r"""^[ \t]*GATE_NAME=["']?([^"'\n;]+)""", re.M)
# Checks with no GATE_NAME of their own: the text that shows a hook holds one, and the name it is listed by.
_MARKERS = {"SIZE-RAISE-1": "Size baseline cap"}
# Checks OliverCode deleted on purpose, so a sync removes them. Name a check here when you delete it.
RETIRED_CHECKS = ("Archived content", "Code style", "Duplicate text", "Icons / Emojis", "Size baseline cap", "Size ratchet",
                  "Skill citations", "Version files", "Workflow push auth safety")


def _checks(text: str) -> list[str]:
    return list(dict.fromkeys(_GATE_NAME.findall(text) + [name for marker, name in _MARKERS.items() if marker in text]))


def hook_losses(root: Path, templates_dir: Path, private_only: bool, names: tuple[str, ...]) -> list[str]:
    """One line for each check that replacing the repo's `.githooks` files in NAMES would drop, with the file to delete to accept it, or [].
    A check in RETIRED_CHECKS is no loss.

    A leftover pre-commit-private, which a sync deletes, is compared with the new pre-commit. A file the shared source did not build,
    and a pre-commit or commit-msg that names no check, cannot be listed, so it counts as a loss too.
    docs/GATES.md ("Kept hooks") holds the rule."""
    live = live_hook(private_only)
    losses = []
    for name in names:
        hook = root / ".githooks" / name
        if not os.path.lexists(hook):
            continue
        new = (templates_dir / (live if name.startswith("pre-commit") else name)).read_bytes()
        old = hook.read_bytes() if hook.is_file() else None
        if old == new:
            continue
        text = (old or b"").decode("utf-8", errors="replace")
        if not _BUILT.search("\n".join(text.splitlines()[:5])) or (name != "pre-push" and not _GATE_NAME.search(text)):
            losses.append(f"{hook} is not a hook OliverCode's shared source built with named checks, so its checks cannot be listed. "
                          f"To accept replacing it, delete {hook}")
            continue
        kept = _checks(new.decode("utf-8", errors="replace"))
        losses += [f'the check "{check}" would go, because the new hook does not hold it. To accept the loss, delete {hook}'
                   for check in _checks(text) if check not in kept and check not in RETIRED_CHECKS]
    return losses


def lacks_pii_scan(root: Path) -> bool:
    """Whether a pre-commit the repo holds, or a leftover pre-commit-private, runs no PII scan, which a sync is about to add."""
    return any(hook.is_file() and "PII" not in _checks(hook.read_text(encoding="utf-8", errors="replace"))
               for hook in (root / ".githooks" / "pre-commit", root / ".githooks" / "pre-commit-private"))


def retired_checks(root: Path) -> list[str]:
    """Each retired check the repo's hook files still hold, which a sync removes."""
    hooks = [root / ".githooks" / name for name in HOOK_FILES]
    return list(dict.fromkeys(check for hook in hooks if hook.is_file()
                              for check in _checks(hook.read_text(encoding="utf-8", errors="replace")) if check in RETIRED_CHECKS))


def stranded_hooks(root: Path) -> list[str]:
    """One line for each hook git runs today from a folder other than `.githooks`, which a sync stops by moving core.hooksPath there."""
    shown = gitfiles.out(root, "rev-parse", "--git-path", "hooks", check=True).rstrip("\n")
    folder = root / shown  # an absolute path replaces root
    if folder.resolve() == (root / ".githooks").resolve() or not folder.is_dir():
        return []
    # A hook name holds no dot, which leaves out git's *.sample files.
    return [f"the hook {hook} would go, because git stops running it when core.hooksPath moves to .githooks. To accept the loss, delete {hook}"
            for hook in sorted(folder.iterdir()) if "." not in hook.name and hook.is_file() and os.access(hook, os.X_OK)]


def _committed_bytes(repo_root: Path, installed: Path, filename: str, tracked: bool) -> bytes:
    """The hook as HEAD holds it, which is what every clone gets; an untracked hook is read from disk."""
    if tracked:
        shown = gitfiles.run(repo_root, "show", f"HEAD:.githooks/{filename}", text=False)
        return shown.stdout if shown.returncode == 0 else b""
    return installed.read_bytes()


def hook_problems(repo_root: Path, templates_dir: Path, private_only: bool, committed: bool = True) -> list[str]:
    """Return human-readable problems with a repo's live hooks, or [] when they match.

    `repo_gates.gate_problem` first catches every state where git runs none of the repo's
    gates: hooksPath unset or pointed away from `.githooks`, the folder or its pre-commit
    missing, or a pre-commit that is not executable. The live pre-commit must then match
    the one template this repo's tag names, so a PII free repo running the private-only
    hook fails. pre-push and commit-msg must match their templates too, because sync-hooks deploys them.
    With `committed` off, only the files git runs are compared, whatever HEAD holds.
    """
    gate = gate_problem(repo_root)
    if gate:
        return [gate]

    hooks_dir = repo_root / ".githooks"
    expected = {"pre-commit": live_hook(private_only),
                "pre-push": "pre-push", "commit-msg": "commit-msg"}

    problems = []
    for filename, template in expected.items():
        installed = hooks_dir / filename
        canonical = templates_dir / template
        if not installed.is_file():
            problems.append(f"no {filename} in {hooks_dir}")
        elif not os.access(installed, os.X_OK):
            problems.append(f"{installed} is not executable, so git skips it")
        elif committed and (tracked := gitfiles.run(repo_root, "ls-files", "--error-unmatch", f".githooks/{filename}", text=False).returncode == 0) \
                and gitfiles.run(repo_root, "status", "--porcelain", "--", f".githooks/{filename}", text=False).stdout.strip():
            problems.append(f"{filename} is tracked but differs from HEAD, so it is hand-edited or uncommitted")
        elif (_committed_bytes(repo_root, installed, filename, tracked) if committed else installed.read_bytes()) != canonical.read_bytes():
            problems.append(f"{filename} diverges from the {template} template")

    return problems


# The client-side hooks a repo's own hooks folder runs on a commit or a push.
GIT_HOOKS = ("pre-commit", "commit-msg", "prepare-commit-msg", "pre-push", "pre-merge-commit", "post-commit")


def own_hooks_path(root: Path) -> str:
    """The repo's own hooks folder, such as .husky, when core.hooksPath names a relative folder inside the repo other than .githooks that holds
    a git hook file, else "". The stopped-hook check in health and the fleet sync use it.

    Such a repo already runs its own hooks, so sync-hooks leaves the setting alone. A folder with no hook file, such as scripts or an
    empty .husky, runs no hook at all, so health still reports the stopped gates."""
    configured = hooks_path(root)
    if not configured or Path(configured).expanduser().is_absolute():
        return ""
    folder = (root / configured).resolve()
    inside = root.resolve() in folder.parents and ".git" not in folder.relative_to(root.resolve()).parts
    has_hook = folder.is_dir() and any((folder / name).is_file() for name in GIT_HOOKS)
    return configured if inside and folder != (root / ".githooks").resolve() and has_hook else ""
