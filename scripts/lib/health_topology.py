"""Topology checks: a remote that no longer exists, a tracked file over GitHub's size limit, the python3 and gh this checkout runs with,
and the PATH that reaches it.

The gates cover the content of a commit. These checks read outside the framework repo, so each degrades to WARN
when that context is absent and a standalone clone stays HEALTHY.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from lib import gitfiles
from lib.cli import MIN_PYTHON, MIN_PYTHON_TEXT, PYTHON_FIX, gh_problem, python_version
from lib.health_report import FAILED, NOTHING, PASSED, WARNED, Tally, fail, info, ok, section, warn
from lib.local_config import claude_dir as _claude_dir

GITHUB_FILE_LIMIT = 100 * 1024 * 1024


def _gh_auth_status() -> subprocess.CompletedProcess:
    return subprocess.run(["gh", "auth", "status"], capture_output=True, text=True, timeout=30)


def _check_remotes_resolve(repos: list[tuple[str, Path]]) -> Tally:
    """Every repo's origin must exist on its host: a deleted or renamed remote has no local symptom, and the work is simply not
    backed up anywhere.

    Only a host that answers and denies the repo fails. A network error is unverified, so it warns, and a repo with no origin is a
    legitimate local-only repo.
    """
    section("Remote reachability")
    total = NOTHING
    passed = 0

    def _probe(path_url):
        path, url = path_url
        try:
            return subprocess.run(["git", "-C", str(path), "ls-remote", "--exit-code", "-h", url], capture_output=True, text=True, timeout=25)
        except subprocess.TimeoutExpired:
            return None

    present = [(n, p) for n, p in repos if (p / ".git").exists()]
    urls = {p: gitfiles.out(p, "remote", "get-url", "origin").strip() for _, p in present}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as pool:  # the probes wait on the network, so they run together
        todo = [p for _, p in present if urls[p]]
        probed = dict(zip(todo, pool.map(_probe, [(p, urls[p]) for p in todo])))
    for name, path in present:
        url = urls[path]
        if not url:
            total += warn(f"{name}: no origin remote — local only, nothing to verify")
            continue
        r = probed.get(path)
        if r is None:
            total += warn(f"{name}: remote check timed out — unverified")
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
                total += fail(f"{name}: origin does not exist ({url}) — this repo is not backed up")
            else:  # a signed-out gh gets "not found" for a private repo too, so it is not proof (#1886)
                total += warn(f"{name}: origin not found ({url}) while gh is signed out — unverified")
        elif "could not resolve host" in err or "network" in err or "timed out" in err:
            total += warn(f"{name}: host unreachable — unverified, so only a warning")
        else:
            total += warn(f"{name}: origin unverified ({err.strip().splitlines()[0][:70] if err.strip() else 'no detail'})")
    if passed and not total.failed:
        print(f"  [OK] {passed} remote(s) reachable")
    elif not (passed or total.failed or total.warned):
        total = warn("no repo with a remote to check — skipping")
    return total + Tally(passed=passed)


def _check_oversized_tracked(repos: list[tuple[str, Path]]) -> Tally:
    """No tracked file may exceed GitHub's 100MB per-file limit: the push is rejected, and once the file is in history, deleting it
    from the tree does not fix the push."""
    section("Tracked file sizes")
    total = NOTHING
    for name, path in repos:
        if not (path / ".git").exists():
            continue
        r = gitfiles.run(path, "-c", "core.quotepath=false", "ls-files", "-z")  # run, not tracked_files: a failed ls-files is a WARN row
        if r.returncode != 0:
            total += warn(f"{name}: git ls-files failed, so file sizes were not checked")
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
        if over:
            for rel, size in over[:5]:
                print(f"  [FAIL] {name}: {rel} is {size // (1024*1024)}MB — GitHub rejects over 100MB")
            total += FAILED
        else:  # one warning per repo, however many files it could not read
            total += WARNED if unreadable else PASSED
    if total.passed and not total.failed:
        print(f"  [OK] {total.passed} repo(s) under the limit")
    elif total == NOTHING:
        total = warn("no git repo to check — skipping")
    return total


def _check_python() -> Tally:
    """The `python3` a shell finds must meet MIN_PYTHON (lib/cli.py): the hooks and gates run under it, and an older one parses some
    of them and fails on others."""
    section("Python")
    exe = shutil.which("python3")
    found = python_version(exe) if exe else None
    if found is None:
        return fail(f"python3 not found or not runnable. Need Python {MIN_PYTHON_TEXT} or newer: {PYTHON_FIX}")
    if found < MIN_PYTHON:
        return fail(f"python3 is {found[0]}.{found[1]} ({exe}), and OliverCode needs {MIN_PYTHON_TEXT} or newer: {PYTHON_FIX}")
    return ok(f"python3 is {found[0]}.{found[1]}, at or above the minimum {MIN_PYTHON_TEXT}")


def _check_gh_version(problem=gh_problem) -> Tally:
    """The `gh` a shell finds must meet MIN_GH, because the commands that read issues and comments page the REST API with `--paginate --slurp`."""
    section("GitHub CLI version")
    old = problem()
    return fail(old) if old else ok("gh is new enough, or not installed (its own check reports that)")


def _check_gh_auth(runner=None) -> Tally:
    """`gh` must be signed in, because the backlog skill and the board checks all run through it.

    Health must exit 0 on a clone with no local context (docs/SETUP.md), so a missing gh and a signed-out gh
    are both warnings. `runner` stands in for `gh auth status` in tests.
    """
    section("GitHub CLI")
    state, line = _gh_verdict(runner)
    return {"ok": ok, "short": fail}.get(state, warn)(line)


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


def _check_path_checkout(claude_md: Path | None = None) -> Tally:
    """The `olivercode` first on PATH must run the checkout that ~/.claude/CLAUDE.md links to.

    Two checkouts on PATH run two versions of the code, so a test of one is a run of the other.
    No CLAUDE.md link or no `olivercode` on PATH is a skip; the activation and launcher checks report those.
    """
    claude_md = claude_md or _claude_dir() / "CLAUDE.md"
    section("One active checkout")
    first = shutil.which("olivercode")
    if not claude_md.is_symlink() or not claude_md.exists() or not first:
        return info("no CLAUDE.md link or no olivercode on PATH — not checked")
    real = Path(first).resolve()
    if real.name != "olivercode" or real.parent.name != "scripts":
        return info(f"`olivercode` on PATH is {first}, which is not a checkout launcher — not checked")
    linked = claude_md.resolve().parent
    runs = real.parent.parent
    if linked == runs:
        return ok(f"`olivercode` on PATH runs the checkout CLAUDE.md links to: {linked}")
    return fail(f"`olivercode` on PATH runs {runs}, but ~/.claude/CLAUDE.md links to {linked}, so tests run one version and the session runs another. "
          f"Put {linked / 'scripts'} before {runs / 'scripts'} on PATH, or remove {runs / 'scripts'} from PATH")
