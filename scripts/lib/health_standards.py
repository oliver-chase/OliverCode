"""Standards checks: the Claude Code hooks, the commit hooks each repo runs and the docs/CONTRACT.md requirements an adopted repo misses."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from datetime import date
from pathlib import Path
from typing import NamedTuple

from lib import claude_settings as _claude_settings
from lib import cli, gitfiles, hygiene, model, repo_gates, repo_state, saved_state, standard
from lib.health_report import row
from lib.repo_state import Problem
from lib.launcher import launcher_problem
from lib.local_config import OC_ROOT, belongs_to_other_device, claude_dir as _claude_dir, has_backlog_config, setting


MANAGED_SETTINGS = Path("/Library/Application Support/ClaudeCode/managed-settings.json")


def _check_managed_hooks_only(managed_path: Path = MANAGED_SETTINGS) -> list[Problem]:
    """Warn when managed settings set `allowManagedHooksOnly` and carry no OliverCode hooks: Claude Code then ignores every hook in ~/.claude/settings.json, so the gates stop with no error.
    A user cannot lift the lock, so this is a WARN that names the fix, and no managed file, an unreadable one or a lock that is off says nothing."""
    if saved_state.read(managed_path).get("allowManagedHooksOnly") is not True:
        return []
    lacking = _claude_settings.missing(managed_path)
    if not lacking:
        return [row("OK", "managed settings lock hooks and carry all OliverCode hooks")]
    return [row("WARN", f"{managed_path} sets allowManagedHooksOnly, so Claude Code ignores the OliverCode hooks in "
                        f"~/.claude/settings.json ({', '.join(lacking)} missing there). Add those hooks to the managed settings, "
                        "since a user cannot lift the lock")]


# The sources a worktree's commit hooks are built from. A worktree builds them from its own branch, so they are older than
# origin/main once main changes any of these after the worktree branched (#902).
GATE_SOURCES = (".githooks", "core/hooks", "scripts/build-hooks.py", "core/templates/project/pre-commit*",
                "core/templates/project/pre-push", "core/templates/project/commit-msg")


def install_base(path: Path) -> str:
    """The ref the install's branch lands on, such as origin/staging, never a literal main."""
    return f"origin/{gitfiles.default_branch(path)}"


def stale_hook(path: Path, base: str | None = None) -> str:
    """Why a worktree's hooks predate `base` (default: the install's branch), or "" if current."""
    base = base or install_base(path)
    if not repo_gates.has_gates(path):
        return ""
    fork = gitfiles.run(path, "merge-base", "HEAD", base, timeout=30)
    if fork.returncode or not fork.stdout.strip():
        return ""
    changed = gitfiles.run(path, "diff", "--name-only", fork.stdout.strip(), base, "--", *GATE_SOURCES, timeout=30)
    if changed.returncode or not changed.stdout.strip():
        return ""
    return f"{changed.stdout.split()[0]} changed on {base} after this worktree branched"


def stale_worktree_hooks(worktrees) -> list[tuple[str, str]]:
    """(path, why) for each worktree whose commit hooks predate the install's branch."""
    return [(wt.path, why) for wt in worktrees if (why := stale_hook(wt.path))]


HOOKS_MARK = " runs commit hooks"


def stale_hook_text(path, why: str) -> str:
    """The one line that names a stale worktree and its fix, shared by `olivercode health` and `olivercode maintain` (#1499)."""
    base = install_base(path)
    return (f"{path}{HOOKS_MARK} older than {base} ({why}). Rebase it with "
            f"`git -C \"{path}\" rebase {base}`, then run `olivercode worktree fix \"{path}\"`. "
            "Once merged (a story's: closed), `olivercode clean --apply` removes it")


def hooks_not_compared_text() -> str:
    """The line when origin/main is not in this checkout, else "". With no origin/main every merge-base fails, so no worktree is named
    stale and nothing was compared (#1886). Shared by `olivercode health` and `olivercode maintain`."""
    base = install_base(OC_ROOT)
    if gitfiles.run(OC_ROOT, "rev-parse", "--verify", "-q", base, timeout=30).returncode:
        return f"{base} is not in this checkout, so hooks were not compared with it"
    return ""


def _check_worktree_hooks() -> list[Problem]:
    """Warn on each linked worktree whose commit hooks predate origin/main, and name it with its fix (#902). It warns because every hook change
    leaves each older branch behind on a correct machine. A worktree with no gates says nothing."""
    from lib import placement
    stale = stale_worktree_hooks(placement.worktrees())
    if not stale:
        if text := hooks_not_compared_text():
            return [row("WARN", text)]
        return [row("OK", f"every worktree's commit hooks are current with {install_base(OC_ROOT)}")]
    return [row("WARN", stale_hook_text(path, why)) for path, why in stale]


RELEASE_DAYS = 7


def _check_release_age(root: Path = OC_ROOT) -> list[Problem]:
    """Warn a maintainer when main has lacked work on the engineBranch for more than RELEASE_DAYS. It only reads: the owner releases."""
    main = gitfiles.RELEASE_BRANCH
    # equal content is nothing to release, though a release cut by hand never holds staging's own commits
    if not (staging := setting("engineBranch")) or not gitfiles.run(root, "diff", "--quiet", f"origin/{main}", f"origin/{staging}", timeout=30).returncode:
        return []
    # shortcut: after a hand-cut release the count and age include its commits until the next promote, which makes main an ancestor of staging
    log = gitfiles.run(root, "log", "--no-merges", "--format=%ct", f"origin/{main}..origin/{staging}", timeout=30)
    times = [int(t) for t in log.stdout.split()]
    if log.returncode or not times or (age := time.time() - min(times)) <= RELEASE_DAYS * 86400:
        return []
    return [row("WARN", f"origin/{main} is {len(times)} commit(s) behind origin/{staging}, the oldest {int(age // 86400)} days old. Release them with `olivercode promote`")]


COMMIT_HOOKS = ("pre-commit", "pre-push", "commit-msg")


def hook_drift(repo: Path, ref: str | None = None) -> list[str]:
    """One line for each commit hook that `ref` holds and the checkout deleted or edits, or that a checkout behind `ref` left different (#1753); the hook or its core/templates source is compared.
    A commit on this branch that `ref` lacks is named as committed, not as a stale checkout (#1886)."""
    ref = ref or install_base(repo)

    def git_code(*args: str) -> int:
        return gitfiles.run(repo, *args, timeout=30).returncode

    found = []
    for name in COMMIT_HOOKS:
        if git_code("cat-file", "-e", f"{ref}:.githooks/{name}"):
            continue  # ref holds no such hook, so there is nothing to compare
        paths = [f".githooks/{name}", f"core/templates/project/{name}"]
        if not os.path.lexists(repo / ".githooks" / name):
            found.append(f"no {name} in {repo / '.githooks'}, which {ref} holds. Restore it with `git -C \"{repo}\" checkout {ref} -- .githooks/{name}`")
        elif git_code("diff", "--quiet", "--", *paths) == 1:
            found.append(f"{name} differs from {ref} by an uncommitted edit. Commit or discard the edit")
        elif git_code("diff", "--quiet", ref, "HEAD", "--", *paths) == 1:
            if git_code("merge-base", "--is-ancestor", "HEAD", ref) == 0:
                found.append(f"{name} differs from {ref}, and this checkout is behind it. Run `git -C \"{repo}\" pull --ff-only`")
            else:
                found.append(f"{name} is committed, not on {ref}. Land the commit that holds it")
    return found


def stopped_hook(repo: Path, oc_root: Path = OC_ROOT, private: bool = False, templates: Path | None = None,
                 drift: list[str] | None = None) -> str:
    """Why git runs none of the repo's commit gates, or the commit hooks that differ from origin/main, or "" when both are right.
    A repo that runs its own hooks folder passes. `drift` is hook_drift(repo), passed in when the caller already read it."""
    if repo_gates.own_hooks_path(repo):
        return ""
    if repo.resolve() == oc_root.resolve():
        # The engine's hooks are symlinks into core/templates, which hook_problems cannot compare, so only the gate is read here.
        problems = [repo_gates.gate_problem(repo)]
    else:
        problems = repo_gates.hook_problems(repo, templates or repo_gates.hook_templates(oc_root), private)
    return "; ".join([p for p in problems if p] + (hook_drift(repo) if drift is None else drift))


def install_linked(oc_root: Path) -> bool:
    """True when ~/.claude/CLAUDE.md links to this checkout, so install ran on this machine."""
    claude_md = _claude_dir() / "CLAUDE.md"
    return claude_md.is_symlink() and claude_md.resolve() == (oc_root / "CLAUDE.md").resolve()


def _check_claude_hooks(claude_dir: Path, oc_root: Path = OC_ROOT) -> list[Problem]:
    """The Claude Code hooks, permissions, launcher and builder token; only a machine where install linked this checkout is expected to carry them, so a fresh clone or CI runner is a warning, not a fail.
    A registered hook whose script is gone is reported either way (#1270)."""
    settings = claude_dir / "settings.json"
    found = []
    if gone := _claude_settings.dead(settings):
        found.append(row("FAIL", f"~/.claude/settings.json runs {len(gone)} hook script(s) that do not exist: {', '.join(gone)} — run `olivercode install`"))
    if not install_linked(oc_root):
        return found + [row("WARN", "install has not linked this checkout on this machine — hooks not checked")]
    lacking = _claude_settings.missing(settings)
    found.append(row("FAIL", f"~/.claude/settings.json lacks {', '.join(lacking)} for this checkout — run `olivercode install`") if lacking
                 else row("OK", f"all {len(_claude_settings.MANAGED)} OliverCode hooks are in ~/.claude/settings.json"))
    exe = _claude_settings.selected_python("/usr/bin:/bin")  # the PATH a desktop app session has
    broken = cli.hook_failures(exe, _claude_settings.HOOKS_DIR, _claude_settings.SCRIPTS) if exe and not lacking else []
    found.append(row("FAIL", f"hooks do not load under {exe}, the Python their command selects: {'; '.join(broken)}. Run `olivercode install`") if broken
                 else row("OK", "every hook loads under the Python its command selects"))
    no_allow = _claude_settings.missing_allow(settings)
    found.append(row("FAIL", f"~/.claude/settings.json permissions.allow lacks {', '.join(no_allow)} — run `olivercode install`") if no_allow
                 else row("OK", "permissions.allow holds the tools a session needs"))
    token = claude_dir / model.TOKEN_FILE
    found.append(row("OK", "builders have their own GitHub token") if model.builder_token(claude_dir)
                 else row("WARN", "no GitHub token for builders, so they run with no GitHub access. Make a fine-grained token at "
                                  "https://github.com/settings/personal-access-tokens/new, limited to the repos builders work on, with Contents read-only, "
                                  f"and save it in {token} (then `chmod 600 {token}`)"))
    gap = launcher_problem(oc_root)
    return found + [row("FAIL", gap) if gap else row("OK", "`olivercode` runs from a new shell")]


# Each credential path git must ignore, with the .gitignore pattern the fix adds for it.
IGNORE_SAMPLES = {".env.local": ".env.local", ".env": ".env", "credentials.pem": "*.pem", "private.key": "*.key", ".secrets/token": ".secrets/*"}
EXCEPTION_LINE = re.compile(r"^- (?P<id>[a-z-]+): (?P<reason>\S.*?)\.? Expires (?P<expires>\d{4}-\d{2}-\d{2})\s*$")


def contract_exceptions(repo: Path) -> dict[str, str]:
    """The reason and date, by requirement id, of each exception under "Contract exceptions" in the repo's docs/repo-structure-contract.md
    whose date has not passed. An unreadable or expired entry grants nothing."""
    try:
        text = (repo / "docs" / "repo-structure-contract.md").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return {}
    section = re.search(r"^#+ Contract exceptions\s*\n(.*?)(?=^#+ |\Z)", text, re.S | re.M)
    granted = {}
    for line in section.group(1).splitlines() if section else []:
        match = EXCEPTION_LINE.match(line)
        if not match:
            continue
        try:
            expires = date.fromisoformat(match["expires"])
        except ValueError:
            continue
        if expires >= date.today():
            granted[match["id"]] = f"{match['reason']} (expires {expires})"
    return granted


class Gap(NamedTuple):
    requirement: str
    why: str
    fix: str
    paths: tuple[str, ...]  # the repo's files that miss the requirement
    needs: tuple[str, ...] = ()  # managed-files: OliverCode's source of each path. ignore: the patterns .gitignore lacks
    warn: bool = False  # a skipped check (origin unreachable): printed as WARN, passes nothing and files no repair story
    lag: bool = False  # managed-files: copies that are only an earlier template. Printed as WARN, but the daily repair still refreshes them (#2559)


def system_map_lack(repo: Path) -> str:
    """What docs/SYSTEM-MAP.md lacks of a diagram and a feature list in a repo with code a person runs, or "" (it adds no Gap, so no repair story)."""
    from lib import policy

    if policy.repo_kind(policy.load(repo)) != "code" or not gitfiles.tracked_files(repo, "--", *(f"*{s}" for s in hygiene.CODE_SUFFIXES)):
        return ""
    path = repo / standard.MAP_FILE
    text = path.read_text(encoding="utf-8", errors="ignore") if path.is_file() else ""
    return " and ".join(name for name, mark in standard.MAP_PARTS if mark not in text)


def _branches_gap(repo: Path) -> Gap | None:
    """One gap naming each origin branch besides its default, and whether clean --apply may delete it. When origin cannot be read the
    check is skipped, a warning and not a pass (#1833, the check conform ran before #1286)."""
    from lib import placement
    listing = gitfiles.run(repo, "ls-remote", "--symref", "origin", timeout=60)  # one round trip answers the default branch and the heads
    if listing.returncode:
        return Gap("branches", "origin cannot be reached, so the branch check is skipped",
                   f"git -C {shlex.quote(str(repo))} ls-remote --symref origin", (), warn=True)
    default = next((line.split()[1].removeprefix("refs/heads/") for line in listing.stdout.splitlines() if line.startswith("ref: ")), "main")
    others = []
    for line in listing.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        name = ref.removeprefix("refs/heads/")
        if not ref.startswith("refs/heads/") or name == default:
            continue
        if gitfiles.run(repo, "cat-file", "-e", f"{sha}^{{commit}}").returncode:
            state = "not safe to delete: its merge state is unknown here"
        elif not placement.held_by_default(repo, sha, f"origin/{default}"):
            state = f"not safe to delete: it has commits not on {default}"
        elif placement.prunable_remote(repo, name):
            state = f"safe to delete: its changes are on {default}"
        else:
            state = f"not safe to delete: its changes are on {default}, and clean keeps it"
        others.append(f"{name} ({state})")
    if not others:
        return None
    return Gap("branches", f"origin has branches besides {default}: " + "; ".join(others),
               "Run olivercode clean --apply; ask the owner about any branch not marked safe, because it may hold unlanded commits", ())


def file_gaps(repo: Path, oc_root: Path) -> list[Gap]:
    """One Gap for each file requirement in docs/CONTRACT.md the repo misses. It only reads."""
    from lib import policy

    gaps = []
    quoted = shlex.quote(str(repo))
    bootstrap = f"olivercode bootstrap {quoted}"
    # Only the repo's own .gitignore counts: this machine's excludes file is switched off, and -v names the file that matched.
    done = gitfiles.run(repo, "-c", f"core.excludesFile={os.devnull}", "check-ignore", "-v", "--no-index", *IGNORE_SAMPLES, timeout=15)
    ignored = set()
    for row in done.stdout.splitlines():
        match, sample = row.split("\t", 1)
        source, _, pattern = match.split(":", 2)
        if Path(source).name == ".gitignore" and not pattern.startswith("!"):  # not .git/info/exclude, and not a re-include
            ignored.add(sample)
    missing = [sample for sample in IGNORE_SAMPLES if sample not in ignored]
    if done.returncode in (0, 1) and missing:  # any other code means git could not answer
        lacking = tuple(IGNORE_SAMPLES[sample] for sample in missing)
        patterns = " ".join(shlex.quote(pattern) for pattern in lacking)
        gaps.append(Gap("ignore", f"git does not ignore {', '.join(missing)}",
                        f"printf '%s\\n' '' {patterns} >> {shlex.quote(str(repo / '.gitignore'))}", (".gitignore",), lacking))
    command = policy.validation_command(repo)
    claude = repo / "CLAUDE.md"
    if command is None:
        gaps.append(Gap("validation", "it has no validation command", bootstrap, ("scripts/validate.sh",)))
    else:
        run = " ".join(command)
        if not claude.is_file() or run.removeprefix("bash ") not in claude.read_text(encoding="utf-8", errors="ignore"):
            line = shlex.quote(f"Run `{run}` before every commit.")
            gaps.append(Gap("validation", f"CLAUDE.md does not name `{run}`", f"printf '%s\\n' '' {line} >> {shlex.quote(str(claude))}", ("CLAUDE.md",)))
        # A builder's commit sets OLIVERCODE_HEADLESS (model.builder_env); a hook that runs the full run must skip it then
        local = repo / ".githooks" / "pre-commit.local"
        hook = local.read_text(encoding="utf-8", errors="ignore") if local.is_file() else ""
        if run.removeprefix("bash ") in hook and "OLIVERCODE_HEADLESS" not in hook:
            fix = f'in .githooks/pre-commit.local, guard the line that runs `{run}` with `[ "${{OLIVERCODE_HEADLESS:-0}}" = 1 ] ||`'
            why = cli.gap_line(f"The repo's pre-commit.local runs `{run}` and never reads OLIVERCODE_HEADLESS, so a builder's commit repeats the full validation", fix)
            gaps.append(Gap("headless-validation", why, "", (".githooks/pre-commit.local",), warn=True))
    manifest = json.loads((oc_root / "shared" / "project-bootstrap-manifest.json").read_text(encoding="utf-8"))
    changed, lagging = [], []
    # The repo holding the manifest is OliverCode, which keeps these templates under core/templates/ and has no root copies to check
    entries = [] if (repo / "shared" / "project-bootstrap-manifest.json").is_file() else manifest["templatedFiles"]
    for entry in entries:
        if not (entry["mode"] == "strict" and not entry["target"].startswith(".githooks/")  # the hooks requirement reads those
                and repo_state.wanted(repo, entry)):  # a file the repo cannot use is not asked for
            continue
        target = repo / entry["target"]
        if target.is_file() and target.read_bytes() == (oc_root / entry["source"]).read_bytes():
            continue
        # A copy byte for byte an earlier template only lags it, so it warns; a missing or edited copy still fails (#2559)
        (lagging if target.is_file() and gitfiles.shipped(oc_root, entry["source"], target) else changed).append((entry["target"], entry["source"]))
    if changed:
        targets, sources = zip(*changed)
        gaps.append(Gap("managed-files", f"missing or changed: {', '.join(targets)}", bootstrap, targets, sources))
    if lagging:
        targets, sources = zip(*lagging)
        gaps.append(Gap("managed-files", f"behind OliverCode's template: {', '.join(targets)}", bootstrap, targets, sources, lag=True))
    if not (repo / policy.POLICY_FILE).is_file():
        gaps.append(Gap("permission-policy", f"no {policy.POLICY_FILE}, so no command or path is limited", f"olivercode policy init {quoted}",
                        (policy.POLICY_FILE,)))
    if gap := _branches_gap(repo):
        gaps.append(gap)
    if sys.platform == "darwin":
        listed = gitfiles.run(repo, "ls-files", "-z", "--", *(f"*{s}" for s in standard.LAUNCH_SUFFIXES)).stdout.split("\0")
        bare = [p for p in listed if p and standard.unmocked((repo / p).read_text(encoding="utf-8", errors="ignore") if (repo / p).is_file() else "")]
        if bare:
            why = cli.gap_line(f"{', '.join(bare)} launches Chromium with a profile folder and no mock keychain flag, so macOS may raise a keychain dialog",
                               f"add {standard.KEYCHAIN_FLAGS} to the launch")
            gaps.append(Gap("browser-keychain", why, "", tuple(bare), warn=True))
    if gap := _needs_gap(repo, oc_root):
        gaps.append(gap)
    return gaps


def _needs_gap(repo: Path, oc_root: Path) -> Gap | None:
    """A warning naming how many files of the repo need OliverCode, or say the scan did not run. It changes nothing: the audit files the repair."""
    scripts = str(oc_root / "skills" / "audit" / "scripts")
    sys.path.insert(0, scripts)
    try:
        import portability
        rows, _ = portability.repo_needs(repo)
    except (ImportError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        return Gap("needs-olivercode", f"the scan for code that needs OliverCode was not checked: {error}", "", (), warn=True)
    finally:
        sys.path.remove(scripts)
    if not rows:
        return None
    files = sorted({rel for _, rel, _ in rows})
    why = f"{len(files)} file(s) need OliverCode to run, and the repo works for no one without it"
    return Gap("needs-olivercode", why, f"ask for an audit of {repo.name}: it files one story that repairs them and proves the same result before and after", tuple(files), warn=True)


def _read_github(stop: dict, requirement: str, read) -> Gap | None:
    """What `read()` finds for one requirement, or a skipped Gap once GitHub is on hold or a read has failed (#1834). The first
    failure sets stop["why"], so no later GitHub read is made in the run. When parallel reads run, the lock guards the check and set,
    never during the read itself."""
    lock = stop.get("_lock")
    if lock:
        lock.acquire()
    try:
        if stop["why"]:
            reason = stop["why"]
        else:
            reason = None
    finally:
        if lock:
            lock.release()
    if reason is None:
        try:
            return read()
        except (OSError, ValueError, KeyError, SystemExit, subprocess.SubprocessError) as exc:
            from lib import gh_budget
            if gh_budget.is_limit(str(exc)):
                gh_budget.note_limit(who="health", resources=gh_budget.limit_resources("gh", str(exc)))
            if lock:
                lock.acquire()
            try:
                if not stop["why"]:
                    stop["why"] = f"the GitHub read failed ({exc})"
            finally:
                if lock:
                    lock.release()
            reason = stop["why"]
    return Gap(requirement, f"{reason}, so the check is skipped", "run olivercode health again once GitHub answers", (), warn=True)


def _github_gaps(repo: Path, stop: dict) -> list[Gap]:
    """The board and delete-on-merge gaps of one repo, each read from GitHub now (#1834). It only reads: the owner changes a board
    with `olivercode backlog-setup` and a setting with the command the gap names, and no repair story is filed for either."""
    from lib import board_api
    from lib.local_config import backlog_config

    def board() -> Gap | None:
        config = backlog_config(repo)
        kanban = board_api.kanban
        problems = kanban.check_baseline(kanban.read_fields_from_gh(config), kanban.load_baseline())
        if not problems:
            return None
        return Gap("board", "; ".join(problems), f"olivercode backlog-setup {shlex.quote(str(repo))} --apply", ())

    def merge(owner: str, name: str) -> Gap | None:
        on = board_api.delete_on_merge(owner, name)
        if on is None:
            raise ValueError("gh api gave no setting")
        if on:
            return None
        return Gap("delete-on-merge", "GitHub keeps the branch of a merged pull request", f"gh repo edit {owner}/{name} --delete-branch-on-merge", (), warn=True)

    gaps = []
    if has_backlog_config(repo):
        gaps.append(_read_github(stop, "board", board))
    origin = board_api.origin_owner_name(repo)
    if origin:
        gaps.append(_read_github(stop, "delete-on-merge", lambda: merge(*origin)))
    return [gap for gap in gaps if gap is not None]


def _check_standards(oc_root: Path, private: dict[str, Path]) -> list[Problem]:
    """One line for each requirement of docs/CONTRACT.md an adopted repo misses, naming the repo, the requirement and the fix (#1600); an adopted repo holds QUALITY_BASELINE.md or docs/backlog-config.json and sits under repoRoot or in privateRepos.
    It reads only the files a repo holds now and changes no repo, and returns one Problem for each repo and cause, which health_report.lines groups into one line for each cause."""
    from concurrent.futures import ThreadPoolExecutor
    from lib import gh_budget, placement

    linked = install_linked(oc_root)
    problems = [] if linked else [Problem("", "install has not linked this checkout on this machine, so commit hooks are not checked", level="WARN")]
    github = {"why": "GitHub is on a rate-limit hold" if gh_budget.blocked_until() else "", "_lock": threading.Lock()}
    templates = repo_gates.hook_templates(oc_root) if linked else None
    listed = {path.resolve() for path in private.values()}
    found = [(path.name, path) for path in repo_state.repos_under_root(placement.config().root, oc_root)
             if path.resolve() not in listed and not gitfiles.is_worktree(path)]
    oc_origin = repo_state.origin(oc_root)

    # Filter repos serially to build the list to check
    to_check = []
    skipped_infos = []
    for name, path in [(oc_root.name, oc_root), *private.items(), *found]:
        engine = path.resolve() == oc_root.resolve()
        if not (path / ".git").exists() or (engine and not linked):
            continue
        if not engine:
            if belongs_to_other_device(name, repo_state.origin(path)):
                continue
            path_origin = repo_state.origin(path)
            if path_origin is not None and path_origin == oc_origin:
                continue
            if not (path / "QUALITY_BASELINE.md").is_file() and not has_backlog_config(path):
                skipped_infos.append(Problem("", "no QUALITY_BASELINE.md, so it has not adopted the standards and nothing is checked", level="INFO", repo=name))
                continue
            if repo_state.skipped(name, path):
                continue
            if lack := system_map_lack(path):
                skipped_infos.append(Problem("", f"{standard.MAP_FILE} is missing {lack}", level="INFO", repo=name))
        to_check.append((name, path, path.resolve() == oc_root.resolve()))

    # Worker function to check one repo
    def check_repo(item):
        name, path, engine = item
        result_gaps = []
        result_info = []

        if not engine:
            result_gaps = [(*gap[:3], gap.warn or gap.lag) for gap in file_gaps(path, oc_root) + _github_gaps(path, github)]

        if linked:
            drift = hook_drift(path)
            is_private, reason, public = (False, "", False) if engine else repo_gates.hook_variant(path, held=bool(github["why"]))
            if public:
                result_gaps.append(("pii-tag", f'docs/PII-GATE.json tags it private only ({reason}) but GitHub reports it public, so its hook runs the PII scan',
                                   f'make the repo private, or remove "privateOnly" from docs/PII-GATE.json in {path} and commit it', False))
            why = stopped_hook(path, oc_root, is_private, templates, drift)
            if why:
                fix = repo_gates.fix_command(path) if engine else f"olivercode sync-hooks {shlex.quote(str(path))} --commit --story N"
                current = not engine and not repo_gates.hook_problems(path, templates, is_private, committed=False) and not drift
                result_gaps.append(("hooks", why, fix, current))

        return name, path, result_gaps, result_info

    # Run checks in parallel with a pool of 8 workers
    repo_results = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        repo_results = list(pool.map(check_repo, to_check))

    # Build problems from results in the same order
    for name, path, gaps, result_info in repo_results:
        problems.extend(result_info)
        granted = contract_exceptions(path)
        for requirement, why, fix, warning in gaps:
            if requirement in granted:
                problems.append(Problem(requirement, granted[requirement], level="EXCEPTION", repo=name))
            else:
                problems.append(Problem(requirement, why, level="WARN" if warning else "FAIL", repo=name, path=str(path), fix=fix))
        if all(requirement in granted for requirement, *_ in gaps):
            problems.append(Problem("", "misses no standard that health checks", level="OK", repo=name))

    problems.extend(skipped_infos)
    return problems
