"""Topology checks: a remote that no longer exists, a tracked file over GitHub's size limit, the python3 and gh this checkout runs with,
and the PATH that reaches it.

The gates cover the content of a commit. These checks read outside the framework repo, so each degrades to WARN
when that context is absent and a standalone clone stays HEALTHY.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lib import gh_budget, gitfiles
from lib.cli import MIN_PYTHON, MIN_PYTHON_TEXT, PYTHON_FIX, gh_problem, python_version
from lib.health_report import row
from lib.repo_state import Problem
from lib.local_config import claude_dir as _claude_dir

GITHUB_FILE_LIMIT = 100 * 1024 * 1024


def _gh_auth_status() -> subprocess.CompletedProcess:
    return gh_budget.run(["auth", "status"], lane=None, timeout=30)


def _check_remotes_resolve(repos: list[tuple[str, Path]]) -> list[Problem]:
    """Every repo's origin must exist on its host: a deleted or renamed remote has no local symptom, and the work is simply not
    backed up anywhere.

    Only a host that answers and denies the repo fails. A network error is unverified, so it warns, and a repo with no origin is a
    legitimate local-only repo.
    """
    found: list[Problem] = []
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
            found.append(row("WARN", f"{name}: no origin remote — local only, nothing to verify"))
            continue
        r = probed.get(path)
        if r is None:
            found.append(row("WARN", f"{name}: remote check timed out — unverified"))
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
                found.append(row("FAIL", f"{name}: origin does not exist ({url}) — this repo is not backed up"))
            else:  # a signed-out gh gets "not found" for a private repo too, so it is not proof (#1886)
                found.append(row("WARN", f"{name}: origin not found ({url}) while gh is signed out — unverified"))
        elif "could not resolve host" in err or "network" in err or "timed out" in err:
            found.append(row("WARN", f"{name}: host unreachable — unverified, so only a warning"))
        else:
            found.append(row("WARN", f"{name}: origin unverified ({err.strip().splitlines()[0][:70] if err.strip() else 'no detail'})"))
    if passed and not any(p.level == "FAIL" for p in found):
        found.append(row("OK", f"{passed} remote(s) reachable"))
    elif not (passed or found):
        found.append(row("WARN", "no repo with a remote to check — skipping"))
    return found


def _check_branch_rules(repos: list[tuple[str, Path]]) -> list[Problem]:
    """Each GitHub repo's default branch must be protected from a force push and a delete by a rule on GitHub, so a missed local guard
    cannot lose work. A missing rule warns with the command that restores it. A read GitHub refuses, as on a plan with no rules, warns
    once for the run."""
    from lib import backlog_setup, repo_state  # noqa: PLC0415 -- backlog_setup loads the skills path, which health needs nowhere else
    api = backlog_setup.Api()
    found: list[Problem] = []
    passed = 0
    for name, path in repos:
        slug = repo_state.origin(path) if (path / ".git").exists() else None
        if not slug:
            continue
        try:
            if backlog_setup.branch_wall(api, slug):
                passed += 1
            else:
                found.append(row("WARN", f"{name}: {slug} has no GitHub rule refusing a force push or delete of its default branch. "
                                         f"Add it: {backlog_setup.wall_restore_command(path)}"))
        except backlog_setup.SetupError as exc:
            found.append(row("WARN", f"branch rules were not checked ({exc}), so this plan or account may not allow them"))
            break
    if passed and not found:
        found.append(row("OK", f"{passed} repo(s) protect the default branch on GitHub"))
    return found


def _check_oversized_tracked(repos: list[tuple[str, Path]]) -> list[Problem]:
    """No tracked file may exceed GitHub's 100MB per-file limit: the push is rejected, and once the file is in history, deleting it
    from the tree does not fix the push."""
    found: list[Problem] = []
    passed = 0
    for name, path in repos:
        if not (path / ".git").exists():
            continue
        r = gitfiles.run(path, "-c", "core.quotepath=false", "ls-files", "-z")  # run, not tracked_files: a failed ls-files is a WARN row
        if r.returncode != 0:
            found.append(row("WARN", f"{name}: git ls-files failed, so file sizes were not checked"))
            continue
        over = []
        unreadable = False
        for rel in filter(None, r.stdout.split("\0")):
            f = path / rel
            try:
                if f.is_file() and f.stat().st_size > GITHUB_FILE_LIMIT:
                    over.append((rel, f.stat().st_size))
            except OSError:
                found.append(row("WARN", f"{name}: cannot stat {rel}, so it is not in the size check"))
                unreadable = True
        if over:
            found += [row("FAIL", f"{name}: {rel} is {size // (1024*1024)}MB — GitHub rejects over 100MB") for rel, size in over[:5]]
        elif not unreadable:
            passed += 1
    if passed and not any(p.level == "FAIL" for p in found):
        found.append(row("OK", f"{passed} repo(s) under the limit"))
    elif not found and not passed:
        found.append(row("WARN", "no git repo to check — skipping"))
    return found


def _check_python() -> list[Problem]:
    """The `python3` a shell finds must meet MIN_PYTHON (lib/cli.py): the hooks and gates run under it, and an older one parses some
    of them and fails on others."""
    exe = shutil.which("python3")
    found = python_version(exe) if exe else None
    if found is None:
        return [row("FAIL", f"python3 not found or not runnable. Need Python {MIN_PYTHON_TEXT} or newer: {PYTHON_FIX}")]
    if found < MIN_PYTHON:
        return [row("FAIL", f"python3 is {found[0]}.{found[1]} ({exe}), and OliverCode needs {MIN_PYTHON_TEXT} or newer: {PYTHON_FIX}")]
    return [row("OK", f"python3 is {found[0]}.{found[1]}, at or above the minimum {MIN_PYTHON_TEXT}")]


def _check_gh_version(problem=gh_problem) -> list[Problem]:
    """The `gh` a shell finds must meet MIN_GH, because the commands that read issues and comments page the REST API with `--paginate --slurp`."""
    old = problem()
    return [row("FAIL", old) if old else row("OK", "gh is new enough, or not installed (its own check reports that)")]


def _check_gh_auth(runner=None) -> list[Problem]:
    """`gh` must be signed in, because the backlog skill and the board checks all run through it.

    Health must exit 0 on a clone with no local context (docs/SETUP.md), so a missing gh and a signed-out gh
    are both warnings. `runner` stands in for `gh auth status` in tests.
    """
    state, line = _gh_verdict(runner)
    return [row({"ok": "OK", "short": "FAIL"}.get(state, "WARN"), line)]


CLAUDE_LOGIN_WARN_DAYS = 7


def _claude_auth_status() -> subprocess.CompletedProcess:
    return subprocess.run(["claude", "auth", "status", "--json"], capture_output=True, text=True, timeout=30)


def _check_claude_auth(runner=None) -> list[Problem]:
    """The `claude` login must hold through an unattended run, so health warns when it is signed out or expires within seven days.

    Only `loggedIn` and `loginExpiresAt` are read, so no account detail is printed. A missing claude, a later date or no date is
    silent. `runner` stands in for `claude auth status --json` in tests.
    """
    try:
        result = (runner or _claude_auth_status)()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return [row("SKIP", "claude is not installed, so its login is not checked")]
    try:
        status = json.loads(result.stdout or "{}")
    except ValueError:
        return [row("WARN", "claude auth status printed no readable status. Run: claude auth status")]
    if not status.get("loggedIn"):
        return [row("WARN", "claude is signed out, so unattended runs will stop. Run: claude auth login")]
    raw = status.get("loginExpiresAt")
    if raw is None:
        return [row("OK", "claude is signed in and reports no login expiry date")]
    expires = _login_expiry(raw)
    if expires is None:
        return [row("WARN", f"claude reported a login expiry that health cannot read ({raw}). Run: claude auth login")]
    if expires - datetime.now(timezone.utc) <= timedelta(days=CLAUDE_LOGIN_WARN_DAYS):
        return [row("WARN", f"claude login expires {expires:%Y-%m-%d}, within {CLAUDE_LOGIN_WARN_DAYS} days, and unattended runs stop "
                            "when it lapses. Run: claude auth login")]
    return [row("OK", f"claude login runs until {expires:%Y-%m-%d}")]


def _login_expiry(value) -> datetime | None:
    """`loginExpiresAt` as an aware datetime: an ISO-8601 string, or a number of epoch seconds or milliseconds."""
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, timezone.utc)
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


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


def _check_path_checkout(claude_md: Path | None = None) -> list[Problem]:
    """The `olivercode` first on PATH must run the checkout that ~/.claude/CLAUDE.md links to.

    Two checkouts on PATH run two versions of the code, so a test of one is a run of the other.
    No CLAUDE.md link or no `olivercode` on PATH is a skip; the activation and launcher checks report those.
    """
    claude_md = claude_md or _claude_dir() / "CLAUDE.md"
    first = shutil.which("olivercode")
    if not claude_md.is_symlink() or not claude_md.exists() or not first:
        return [row("INFO", "no CLAUDE.md link or no olivercode on PATH — not checked")]
    real = Path(first).resolve()
    if real.name != "olivercode" or real.parent.name != "scripts":
        return [row("INFO", f"`olivercode` on PATH is {first}, which is not a checkout launcher — not checked")]
    linked = claude_md.resolve().parent
    runs = real.parent.parent
    if linked == runs:
        return [row("OK", f"`olivercode` on PATH runs the checkout CLAUDE.md links to: {linked}")]
    return [row("FAIL", f"`olivercode` on PATH runs {runs}, but ~/.claude/CLAUDE.md links to {linked}, so tests run one version and the session runs another. "
          f"Put {linked / 'scripts'} before {runs / 'scripts'} on PATH, or remove {runs / 'scripts'} from PATH")]
