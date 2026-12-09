"""Topology checks: a remote that no longer exists, a tracked file over GitHub's size limit, the commits this checkout is behind,
the python3 and gh it runs with, and the launcher and PATH that reach it.

The gates cover the content of a commit. These checks read outside the framework repo, so each degrades to WARN
when that context is absent and a standalone clone stays HEALTHY. `cmd_health.py` imports them.
Every check returns (passed, failed, skipped), and one that prints [WARN] adds warned as a fourth value, for the launcher's tally.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from lib import gitfiles
from lib.cli import MIN_PYTHON, MIN_PYTHON_TEXT, PYTHON_FIX, gh_problem, python_version
from lib.local_config import OC_ROOT, setting
from lib.local_config import claude_dir as _claude_dir

GITHUB_FILE_LIMIT = 100 * 1024 * 1024


def _gh_auth_status() -> subprocess.CompletedProcess:
    return subprocess.run(["gh", "auth", "status"], capture_output=True, text=True, timeout=30)


def _check_remotes_resolve(repos: list[tuple[str, Path]]) -> tuple[int, ...]:
    """Every repo's origin must actually exist on the remote host.

    A deleted or renamed remote is the failure mode with no local symptom at all:
    committing keeps working, `git status` stays clean, and the work is simply not
    backed up anywhere.

    Only a host that answers and DENIES the repo counts as a FAIL. Two cases that
    look similar are deliberately warnings instead:
      - a network error means unverifiable, so it only warns
      - no origin at all is a local-only repo, which is a legitimate state; a fresh
        `git init` scratch repo has no remote and is not a governance failure
    """
    print("\nRemote reachability:")
    passed = failed = warned = 0

    def _origin(path: Path) -> str:
        return gitfiles.out(path, "remote", "get-url", "origin").strip()

    def _probe(args):
        path, url = args
        try:
            return subprocess.run(["git", "-C", str(path), "ls-remote", "--exit-code", "-h", url], capture_output=True, text=True, timeout=25)
        except subprocess.TimeoutExpired:
            return None

    present = [(n, p) for n, p in repos if (p / ".git").exists()]
    urls = {p: _origin(p) for _, p in present}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as pool:  # the probes wait on the network, so they run together
        todo = [(n, p) for n, p in present if urls[p]]
        probed = dict(zip([p for _, p in todo], pool.map(_probe, [(p, urls[p]) for _, p in todo])))
    for name, path in repos:
        if not (path / ".git").exists():
            continue
        url = urls[path]
        if not url:
            print(f"  [WARN] {name}: no origin remote — local only, nothing to verify")
            warned += 1
            continue
        r = probed.get(path)
        if r is None:
            print(f"  [WARN] {name}: remote check timed out — unverified")
            warned += 1
            continue
        err = (r.stderr or "").lower()
        if r.returncode == 0:
            passed += 1
        elif "not found" in err or "does not exist" in err:
            try:  # gh missing or hung is signed out, not a failure
                signed_in = _gh_auth_status().returncode == 0
            except (OSError, subprocess.SubprocessError):
                signed_in = False
            if signed_in:
                print(f"  [FAIL] {name}: origin does not exist ({url}) — this repo is not backed up")
                failed += 1
            else:  # a signed-out gh gets "not found" for a private repo too, so it is not proof (#1886)
                print(f"  [WARN] {name}: origin not found ({url}) while gh is signed out — unverified")
                warned += 1
        elif "could not resolve host" in err or "network" in err or "timed out" in err:
            print(f"  [WARN] {name}: host unreachable — unverified, so only a warning")
            warned += 1
        else:
            print(f"  [WARN] {name}: origin unverified ({err.strip().splitlines()[0][:70] if err.strip() else 'no detail'})")
            warned += 1
    if passed and not failed:
        print(f"  [OK] {passed} remote(s) reachable")
    elif not (passed or failed or warned):
        print("  [WARN] no repo with a remote to check — skipping")
        warned = 1
    return passed, failed, 0, warned


def _check_oversized_tracked(repos: list[tuple[str, Path]]) -> tuple[int, ...]:
    """No tracked file may exceed GitHub's 100MB per-file hard limit.

    Over that, the push is rejected outright -- and if the file is already in
    history, no amount of deleting it from the tree fixes the push. Catching it at
    the tracked-file stage is the only cheap moment.
    """
    print("\nTracked file sizes:")
    passed = failed = warned = 0
    for name, path in repos:
        if not (path / ".git").exists():
            continue
        r = gitfiles.run(path, "-c", "core.quotepath=false", "ls-files", "-z")  # run, not tracked_files: a failed ls-files is a WARN row
        if r.returncode != 0:
            print(f"  [WARN] {name}: git ls-files failed, so file sizes were not checked")
            warned += 1
            continue
        over = []
        unreadable = False
        for rel in filter(None, r.stdout.split("\0")):
            f = path / rel
            try:
                if f.is_file() and f.stat().st_size > GITHUB_FILE_LIMIT:
                    over.append((rel, f.stat().st_size))
            except OSError:
                print(f"  [WARN] {name}: cannot stat {rel}, so it is not in the size check")
                unreadable = True
                continue
        if over:
            for rel, size in over[:5]:
                print(f"  [FAIL] {name}: {rel} is {size // (1024*1024)}MB — GitHub rejects over 100MB")
            failed += 1
        elif unreadable:  # one warning per repo, however many files it could not read
            warned += 1
        else:
            passed += 1
    if passed and not failed:
        print(f"  [OK] {passed} repo(s) under the limit")
    elif not (passed or failed or warned):
        print("  [WARN] no git repo to check — skipping")
        warned = 1
    return passed, failed, 0, warned


def _check_commits_behind(oc_root: Path) -> tuple[int, ...]:
    """Print how many commits this checkout is behind upstream/main (origin/main on a clone) and their one-line log.

    Reads only refs already fetched, so health stays offline. A checkout with neither remote ref has nothing to compare.
    """
    for ref in ("upstream/main", "origin/main"):
        done = gitfiles.run(oc_root, "log", "--oneline", f"HEAD..{ref}", timeout=30)
        if done.returncode == 0:
            break
    else:
        print("  [INFO] no upstream/main or origin/main fetched, so the commits behind were not counted")
        return 0, 0, 0
    lines = done.stdout.splitlines()
    if not lines:
        print(f"  [OK] level with {ref}")
        return 1, 0, 0
    print(f"  [WARN] {len(lines)} commit(s) behind {ref}. Run `olivercode update`. Newest first:")
    for line in lines[:15]:
        print(f"         {line}")
    return 0, 0, 0, 1


def _check_python() -> tuple[int, int, int]:
    """The `python3` a shell finds must meet MIN_PYTHON (lib/cli.py).

    The hooks and gates run under that python3. An older one parses some of them and
    fails on others, so a half-working harness looks like a healthy one.
    """
    print("\nPython:")
    exe = shutil.which("python3")
    found = python_version(exe) if exe else None
    if found is None:
        print(f"  [FAIL] python3 not found or not runnable. Need Python {MIN_PYTHON_TEXT} or newer: {PYTHON_FIX}")
        return 0, 1, 0
    if found < MIN_PYTHON:
        print(f"  [FAIL] python3 is {found[0]}.{found[1]} ({exe}), and OliverCode needs {MIN_PYTHON_TEXT} or newer: {PYTHON_FIX}")
        return 0, 1, 0
    print(f"  [OK] python3 is {found[0]}.{found[1]}, at or above the minimum {MIN_PYTHON_TEXT}")
    return 1, 0, 0


def _check_gh_version(problem=gh_problem) -> tuple[int, int, int]:
    """The `gh` a shell finds must meet MIN_GH, because the commands that read issues and comments page the REST API with `--paginate --slurp`."""
    print("\nGitHub CLI version:")
    old = problem()
    if old:
        print(f"  [FAIL] {old}")
        return 0, 1, 0
    print("  [OK] gh is new enough, or not installed (its own check reports that)")
    return 1, 0, 0


def _check_gh_auth(runner=None) -> tuple[int, ...]:
    """`gh` must be signed in, because the backlog skill and the board checks all run through it.

    Health must exit 0 on a clone with no local context (docs/SETUP.md), so a missing gh and a signed-out gh
    are both warnings. The signed-out row names the fix. `runner` stands in for
    `gh auth status` in tests, so no check here makes a live call.
    """
    print("\nGitHub CLI:")
    state, line = _gh_verdict(runner)
    label, counts = {"ok": ("OK", (1, 0, 0)), "short": ("FAIL", (0, 1, 0))}.get(state, ("WARN", (0, 0, 0, 1)))
    print(f"  [{label}] {line}")
    return counts


def _gh_verdict(runner=None) -> tuple[str, str]:
    """(state, line) for `gh auth status`: "missing", "signed_out", "no_scopes", "short" or "ok", with the one line that names
    the fix (#994). A token that lists no scopes is "no_scopes", which health warns on and gh_ready passes."""
    try:
        result = (runner or _gh_auth_status)()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return "missing", "gh is not installed or did not answer. Install it from https://cli.github.com, then run: gh auth login"
    if result.returncode:
        return "signed_out", "gh is signed out, so the backlog and board checks cannot reach GitHub. Run: gh auth login, then gh auth refresh -s project,repo"
    # The token's own record lists its scopes, so no GraphQL point is spent (#994).
    found = re.search(r"Token scopes:\s*(.+)", f"{result.stdout or ''}{result.stderr or ''}")
    if not found:
        return "no_scopes", "gh is signed in and lists no token scopes, as with a fine-grained token, so its project scope is unknown"
    if {"project", "repo"} - set(re.findall(r"'([^']+)'", found.group(1))):
        return "short", "gh is signed in without the repo and project scopes, so repos and the board cannot be reached. Run: gh auth refresh -s project,repo"
    return "ok", "gh is signed in with the repo and project scopes"


def gh_ready() -> str:
    """"" when gh is installed, signed in and holds the repo and project scopes, else the one line that names the fix (#994)."""
    state, line = _gh_verdict()
    return "" if state in ("ok", "no_scopes") else line


def _check_launcher(oc_root: Path, launcher: Path | None = None) -> tuple[int, int, int]:
    """A launcher at /usr/local/bin/olivercode (or the path in OLIVERCODE_LAUNCHER) must reach a launcher that exists.

    After the checkout moves, the link or wrapper keeps pointing at the old folder and every
    `olivercode` call dies with a bare "No such file". No launcher there is a skip.
    """
    launcher = launcher or Path(os.environ.get("OLIVERCODE_LAUNCHER") or "/usr/local/bin/olivercode")
    print("\nLauncher:")
    repair = f"ln -sf {oc_root / 'scripts' / 'olivercode'} {launcher}"
    if not launcher.is_symlink() and not launcher.exists():
        print(f"  [INFO] no launcher at {launcher} — not checked")
        return 0, 0, 0
    if launcher.is_symlink():
        target = os.readlink(launcher)
        if launcher.exists():
            print(f"  [OK] {launcher} reaches {launcher.resolve()}")
            return 1, 0, 0
        print(f"  [FAIL] {launcher} points at {target}, which does not exist. Repair it with: {repair}")
        return 0, 1, 0
    text = launcher.read_text(errors="ignore")
    dead = [p for p in re.findall(r"\"(/[^\"$]+)\"|'(/[^'$]+)'|(?:=|exec \S+ )(/[^\s\"'$]+)", text)
            for p in p if p and not Path(p).exists()]
    if dead:
        print(f"  [FAIL] {launcher} names {dead[0]}, which does not exist. Repair it with: {repair}")
        return 0, 1, 0
    print(f"  [OK] {launcher} reaches an existing launcher")
    return 1, 0, 0


def _check_path_checkout(claude_md: Path | None = None) -> tuple[int, int, int]:
    """The `olivercode` first on PATH must run the checkout that ~/.claude/CLAUDE.md links to.

    Two checkouts on PATH run two versions of the code, so a test of one is a run of the other.
    No CLAUDE.md link or no `olivercode` on PATH is a skip; the activation and launcher checks report those.
    """
    claude_md = claude_md or _claude_dir() / "CLAUDE.md"
    print("\nOne active checkout:")
    first = shutil.which("olivercode")
    if not claude_md.is_symlink() or not claude_md.exists() or not first:
        print("  [INFO] no CLAUDE.md link or no olivercode on PATH — not checked")
        return 0, 0, 0
    real = Path(first).resolve()
    if real.name != "olivercode" or real.parent.name != "scripts":
        print(f"  [INFO] `olivercode` on PATH is {first}, which is not a checkout launcher — not checked")
        return 0, 0, 0
    linked = claude_md.resolve().parent
    runs = real.parent.parent
    if linked == runs:
        print(f"  [OK] `olivercode` on PATH runs the checkout CLAUDE.md links to: {linked}")
        return 1, 0, 0
    print(f"  [FAIL] `olivercode` on PATH runs {runs}, but ~/.claude/CLAUDE.md links to {linked}, so tests run one version and the session runs another. "
          f"Put {linked / 'scripts'} before {runs / 'scripts'} on PATH, or remove {runs / 'scripts'} from PATH")
    return 0, 1, 0


def main_checkout_exists(root: Path) -> bool:
    """True when a checkout of the repo at `root` has main checked out, the users' view."""
    trees = gitfiles.out(root, "worktree", "list", "--porcelain").splitlines()
    return "branch refs/heads/main" in trees


def _check_maintainer(landing: tuple[int, ...]) -> tuple[int, ...]:
    """The Maintainer section: each check a maintainer needs, OK or with its fix. `landing` is the
    canary's result, added to the tally unchanged. A user's install has no section."""
    if not setting("engineBranch"):
        return landing
    print("\nMaintainer:")
    here = gitfiles.out(OC_ROOT, "rev-parse", "--abbrev-ref", "HEAD").strip()
    fix = "run `olivercode install --maintainer`"
    rows = [
        (setting("engineBranch") == "staging", "engineBranch is staging", fix),
        (here == "staging", "this checkout is on staging", fix),
        (main_checkout_exists(OC_ROOT), "a main checkout holds the users' view", fix),
        (bool(landing[0]), "the canary landing passes", "file the story the landing line names"),
    ]
    for ok, what, how in rows:
        print(f"  [OK] {what}" if ok else f"  [FAIL] {what} is not met: {how}")
    bad = sum(not ok for ok, *_ in rows[:3])
    print("  [INFO] this computer is a maintainer" if all(r[0] for r in rows)
          else "  [INFO] this computer is set up as a maintainer, but a check above fails")
    return landing[0] + 3 - bad, bad, landing[2]
