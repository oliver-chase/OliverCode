"""Health checks: vault skill links, voice and design copies, placement drift, repo standards, memory files, computer memory, chat summaries, version, Python and launcher.

`health_topology.py` holds the remote and oversized-file checks, and this file re-exports them. `cmd_health.py` imports these names. Every check returns (passed, failed, skipped) for the launcher's tally.
"""

from __future__ import annotations

import ctypes
import getpass
import json
import os
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import NamedTuple

from lib import claude_settings as _claude_settings
from lib import failure_log, gitfiles, launchd
from lib.cli import MIN_PYTHON, MIN_PYTHON_TEXT, PYTHON_FIX, gh_problem, python_version
from lib.local_config import claude_dir as _claude_dir
from lib.limits import LIMITS_FILE
from lib.usage_sessions import TOKENS
from lib import repo_gates, repo_profiles, repo_state, run_scope
from lib.cmd_repo import wanted
from lib.local_config import OC_ROOT, design_file, setting

from lib.skill_links import broken_links, link_states
from lib.skills_catalog import skill_dirs
from lib.health_topology import _check_oversized_tracked, _check_remotes_resolve  # noqa: E401,F401


def _check_vault_skill_links(skills_root: Path | None, oc_skills: Path | None = None) -> tuple[int, int, int]:
    """Every skill in this machine's skills folder must be symlinked into ~/.claude/skills/.

    A skill under `oc_skills` (OliverCode's own folder) is left to the placement drift check,
    so one bad link prints one FAIL.

    A skill with no matching symlink is invisible to the Skill tool and nothing says
    why. Walks nested skill folders, so a skill under any family subfolder is
    still found. The folder comes from local_config; a machine
    with none set has nothing to check here.
    """
    print("\nSkill links:")
    if skills_root is None:
        print("  [INFO] no skills folder set for this machine (skillsRoot) — not checked")
        return 0, 0, 0
    target_dir = _claude_dir() / "skills"

    if not skills_root.is_dir():
        print(f"  [WARN] skills folder {skills_root} not found — skipping")
        return 0, 0, 1
    if not target_dir.is_dir():
        print("  [WARN] ~/.claude/skills/ not present — skipping")
        return 0, 0, 1

    non_skill_dirs = {"docs"}
    declared = []
    for dirpath, dirnames, filenames in os.walk(skills_root):
        dirnames[:] = [d for d in dirnames if d not in non_skill_dirs and not d.startswith(".")]
        if "SKILL.md" in filenames:
            declared.append(Path(dirpath))
            dirnames[:] = []
    if oc_skills is not None:
        declared = [d for d in declared if not d.resolve().is_relative_to(oc_skills.resolve())]
    declared.sort()

    if not declared:
        print(f"  [WARN] {skills_root} holds no skill with a SKILL.md — skipping")
        return 0, 0, 1

    passed = failed = 0
    states = link_states({d.name: d for d in declared}, target_dir)
    for skill_dir in declared:
        name = skill_dir.name
        link = target_dir / name
        state = states[name]
        if state == "absent":
            print(f"  [FAIL] {name}: not linked into ~/.claude/skills/ — invisible to the Skill tool")
            failed += 1
        elif state == "broken":
            print(f"  [FAIL] {name}: symlink is broken (points at {link.readlink()})")
            failed += 1
        elif state == "real":
            print(f"  [FAIL] {name}: {link} is a folder, not a link")
            failed += 1
        elif state == "elsewhere":
            print(f"  [FAIL] {name}: linked to {link.resolve()}; expected {skill_dir}")
            failed += 1
        else:
            passed += 1
    if passed and not failed:
        print(f"  [OK] all {passed} skills from skillsRoot linked")
    return passed, failed, 0


def _older_release(oc_root: Path, name: str, copy: bytes) -> bool:
    """The copy starts with the text an earlier commit of docs/<name> held, so it is out of date and nobody edited it."""
    def git(*args: str) -> bytes:
        return subprocess.run(["git", "-C", str(oc_root), *args], capture_output=True).stdout
    shared = (git("show", f"{c}:docs/{name}") for c in git("log", "--format=%H", "--", f"docs/{name}").decode().split())
    return any(text and copy.startswith(text) for text in shared)


def _copy_differs(oc_root: Path, root: Path, name: str, source: Path) -> tuple[int, int]:
    """Report a copy that lacks the current shared text, as (failed, skipped): a warning for an older release, a failure for an edit."""
    old = _older_release(oc_root, name, (root / "docs" / name).read_bytes())
    what = "holds an older release of the shared text" if old else "changes the shared text"
    print(f"  [{'WARN' if old else 'FAIL'}] {root.name}/docs/{name} {what} — copy it from {source} and keep its own sections after it")
    return int(not old), int(old)


def _check_voice_copies(oc_root: Path, skills_dir: Path) -> tuple[int, int, int]:
    """A self-contained suite's docs/VOICE.md must start with this repo's docs/VOICE.md.

    A suite may add its own sections after the shared text. Any edit to the shared text
    fails, and a copy of an earlier release warns, since every change here leaves each copy behind.

    A suite ships its own copy so it runs without OliverCode, and nothing else notices
    when one copy is edited and the others are not. A suite is found from its skills
    linked into ~/.claude/skills (<suite>/skills/<name>), so no machine path is
    configured anywhere.
    """
    print("\nVoice copies:")
    canonical = oc_root / "docs" / "VOICE.md"
    if not canonical.is_file():
        print("  [FAIL] docs/VOICE.md missing — CLAUDE.md imports it through ~/.claude/VOICE.md")
        return 0, 1, 0
    if not skills_dir.is_dir():
        print("  [INFO] ~/.claude/skills/ not present — not checked")
        return 0, 0, 0
    suites = set()
    all_roots = set()
    for link in skills_dir.iterdir():
        if not (link.is_symlink() and link.exists()):
            continue
        skill = link.resolve()
        root = skill.parent.parent
        if skill.parent.name == "skills" and root != oc_root.resolve():
            all_roots.add(root)
            if (root / "docs" / "VOICE.md").is_file():
                suites.add(root)
    if not suites:
        print("  [INFO] no installed suite ships docs/VOICE.md — not checked")
        return 0, 0, 0
    passed = failed = skipped = 0
    text = canonical.read_bytes()
    for root in sorted(suites):
        if (root / "docs" / "VOICE.md").read_bytes().startswith(text):
            print(f"  [OK] {root.name}/docs/VOICE.md keeps the shared text")
            passed += 1
        else:
            bad, old = _copy_differs(oc_root, root, "VOICE.md", canonical)
            failed, skipped = failed + bad, skipped + old
    # A repo may follow the shipped DESIGN.md or the owner's own designFile (#995), so either one passes and a repo matching neither fails.
    sources = [c for c in (oc_root / "docs" / "DESIGN.md", design_file(oc_root)) if c.is_file()]
    if sources:
        for root in sorted(r for r in all_roots if (r / "docs" / "DESIGN.md").is_file()):
            text = (root / "docs" / "DESIGN.md").read_bytes()
            if any(text.startswith(source.read_bytes()) for source in sources):
                print(f"  [OK] {root.name}/docs/DESIGN.md keeps the shared text")
                passed += 1
            else:
                bad, old = _copy_differs(oc_root, root, "DESIGN.md", design_file(oc_root))
                failed, skipped = failed + bad, skipped + old
    return passed, failed, skipped


def _check_placement_drift(oc_root: Path) -> tuple[int, int, int]:
    print("\nPlacement drift (docs/RULES.md):")
    passed = 0
    failed = 0
    skipped = 0

    # (a)/(b) Every OliverCode skill must have a live, correctly-targeted symlink at
    # ~/.claude/skills/<name> -- that's the mechanism making it invocable from any repo.
    # ~/.claude/skills/ is a real directory (not one whole-directory symlink) holding a
    # mix of individual symlinks (orchestration + personal) and real, untracked product/
    # GTM and vendor content -- only the symlinked half is checkable from here.
    claude_skills_dir = _claude_dir() / "skills"
    if not claude_skills_dir.is_dir():
        print("  [WARN] ~/.claude/skills/ not present — skipping")
        skipped += 1
    else:
        skills_dir = oc_root / "skills"
        oc_skill_names = [p.name for p in skill_dirs(skills_dir)] if skills_dir.is_dir() else []
        states = link_states({n: skills_dir / n for n in oc_skill_names}, claude_skills_dir)
        installed = [n for n, st in states.items() if st == "ok"]
        missing = [n for n, st in states.items() if st in ("absent", "real")]
        wrong_target = [n for n, st in states.items() if st == "elsewhere"]
        if not oc_skill_names:
            print(f"  [WARN] {skills_dir} holds no skill, so none is checked against ~/.claude/skills/")
            skipped += 1
        elif not installed:
            # Zero symlinks resolve into THIS checkout: it isn't the machine's installed
            # OliverCode (fresh clone, fork, or scratch copy). That's a valid state, not
            # drift, because a stranger's fresh clone must report HEALTHY.
            print(f"  [WARN] this checkout is not the machine's installed OliverCode "
                  f"(no ~/.claude/skills/ symlinks point here) — to install, see docs/SETUP.md")
            skipped += 1
        elif missing:
            print(f"  [FAIL] not symlinked at ~/.claude/skills/: {', '.join(missing)}")
            failed += 1
        elif wrong_target:
            print(f"  [FAIL] symlinked but pointing elsewhere: {', '.join(wrong_target)}")
            failed += 1
        elif "broken" not in states.values():
            print(f"  [OK] all {len(oc_skill_names)} OliverCode skills correctly symlinked at ~/.claude/skills/")
            passed += 1

        broken = broken_links(claude_skills_dir)
        if broken:
            print(f"  [FAIL] broken symlinks in ~/.claude/skills/: {', '.join(broken)}")
            failed += 1
        else:
            passed += 1

    return passed, failed, skipped


def _check_activation_links(claude_dir: Path) -> tuple[int, int, int]:
    """Every activation link in ~/.claude must resolve: CLAUDE.md, VOICE.md and each skill link.

    A link that points at a moved or deleted checkout loads nothing and says nothing, so the
    session runs without the rules. Install re-points them, so each failure prints that command.
    A machine where install never ran has no links, which is a skip.
    """
    passed = failed = 0
    links = [claude_dir / "CLAUDE.md", claude_dir / "VOICE.md", claude_dir / "DESIGN.md"]
    skills = claude_dir / "skills"
    if skills.is_dir():
        links += sorted(p for p in skills.iterdir() if p.is_symlink())
    if not any(p.is_symlink() for p in links[:2]):
        print("  [WARN] no activation links in ~/.claude, so install has not run here")
        return 0, 0, 1
    for link in links:
        if not link.is_symlink():
            continue
        if link.exists():
            passed += 1
        else:
            failed += 1
            print(f"  [FAIL] {link} points at {os.readlink(link)}, which does not exist. "
                  f"Run `olivercode install` from the OliverCode checkout to re-point it")
    if not failed:
        print(f"  [OK] all {passed} activation links resolve")
    return passed, failed, 0


MANAGED_SETTINGS = Path("/Library/Application Support/ClaudeCode/managed-settings.json")


def _check_managed_hooks_only(managed_path: Path = MANAGED_SETTINGS) -> tuple[int, int, int]:
    """Warn when managed settings set `allowManagedHooksOnly` and carry no OliverCode hooks.

    Claude Code then ignores every hook in ~/.claude/settings.json, so the gates stop with no error.
    A user cannot lift the lock, so this is a WARN that names the fix. No managed file, an unreadable
    one or a lock that is off says nothing.
    """
    try:
        managed = json.loads(managed_path.read_text())
    except (OSError, ValueError):
        return 0, 0, 0
    if not isinstance(managed, dict) or managed.get("allowManagedHooksOnly") is not True:
        return 0, 0, 0
    lacking = _claude_settings.missing(managed_path)
    print("\nManaged hooks lock:")
    if not lacking:
        print("  [OK] managed settings lock hooks and carry all OliverCode hooks")
        return 1, 0, 0
    print(f"  [WARN] {managed_path} sets allowManagedHooksOnly, so Claude Code ignores the OliverCode hooks in "
          f"~/.claude/settings.json ({', '.join(lacking)} missing there). Add those hooks to the managed settings, "
          "since a user cannot lift the lock")
    return 0, 0, 1


AUTO_COMPACT_KEY = "autoCompactWindow"  # Claude Code's setting for the context size it summarizes a chat against (#1749)
AUTO_COMPACT_WINDOW = 283_000  # Claude Code summarizes about 33,000 tokens under the window, so near 250,000 (#1749, #1758)
AUTO_COMPACT_RECORD = "auto-compact.json"  # in the OliverCode home: the window install set and when
LARGE_CONTEXT = 300_000  # tokens: with the window install sets, no chat should get this long unsummarized (#1758)
START_WINDOW = 7 * 86400  # seconds: the recent chats whose starting size health measures (#1756)
START_SHARE = 0.4  # a median first call past this share of the compact point means a chat starts heavy (#1756)
EARLY_CALLS = 20  # a summary by this many calls in is an early one (#1756)


def auto_compact_record() -> dict:
    """{"window": tokens, "at": epoch seconds} when install set the auto-compact window, else {}."""
    try:
        data = json.loads((failure_log.home_path() / AUTO_COMPACT_RECORD).read_text())
        return {"window": int(data["window"]), "at": float(data["at"])}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def user_settings(claude_dir: Path) -> dict:
    """The user's settings.json, or {} when it cannot be read or parsed."""
    try:
        return _claude_settings._read(claude_dir / "settings.json")
    except (OSError, ValueError):
        return {}


def compaction_choices(claude_dir: Path) -> list[str]:
    """Each thing that already sets Claude Code's auto-compact window or turns auto-compaction off, by name, in the user's settings,
    the managed settings and the environment. Raises OSError or ValueError for user settings that cannot be read."""
    user = _claude_settings._read(claude_dir / "settings.json")
    both = (user, _read_json(MANAGED_SETTINGS))
    found = []
    for settings in both:
        if AUTO_COMPACT_KEY in settings:
            found.append(f"{AUTO_COMPACT_KEY} {json.dumps(settings[AUTO_COMPACT_KEY])}")
        models = settings.get("modelSettings")
        found += [f"modelSettings.{name}.{AUTO_COMPACT_KEY} {json.dumps(model[AUTO_COMPACT_KEY])}"
                  for name, model in (models.items() if isinstance(models, dict) else ())
                  if isinstance(model, dict) and AUTO_COMPACT_KEY in model]
    envs = [os.environ, *(s["env"] for s in both if isinstance(s.get("env"), dict))]
    if any(e.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW") for e in envs):
        found.append("CLAUDE_CODE_AUTO_COMPACT_WINDOW")
    found += [name for name in ("DISABLE_AUTO_COMPACT", "DISABLE_COMPACT")
              if any(str(e.get(name, "")).lower() not in ("", "0", "false", "no", "off") for e in envs)]
    # Claude Code still reads the switch from ~/.claude.json when the settings do not name it.
    legacy = {} if "autoCompactEnabled" in user else _read_json(claude_dir.parent / ".claude.json")
    if any(s.get("autoCompactEnabled") is False for s in (*both, legacy)):
        found.append("autoCompactEnabled false")
    return found


def low_window(claude_dir: Path) -> int | None:
    """The window the user's settings set when it is under AUTO_COMPACT_WINDOW and nothing else sets a window or turns auto-compaction
    off, else None. Health and install both use it (#1816)."""
    value = user_settings(claude_dir).get(AUTO_COMPACT_KEY)
    try:
        choices = compaction_choices(claude_dir)
    except (OSError, ValueError):
        return None
    if isinstance(value, int) and 0 < value < AUTO_COMPACT_WINDOW and choices == [f"{AUTO_COMPACT_KEY} {value}"]:
        return value
    return None


def low_window_note(window: int) -> str:
    """The note health warns with and install keeps a lower window under: both numbers, and the fix (#1816)."""
    return (f"{AUTO_COMPACT_KEY} {window} in ~/.claude/settings.json is below the {AUTO_COMPACT_WINDOW} that install sets, so long chats "
            f"are summarized more often. To fix it, delete the {AUTO_COMPACT_KEY} line from ~/.claude/settings.json, then run olivercode install")


def _read_json(path: Path) -> dict:
    """The JSON object in `path`, or {} when it is absent, unreadable or not an object."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _chat_calls(projects: Path, since: float, cap: int | None = None):
    """(path, cwd, kind, size, trigger) for each counted line of each local chat written after `since`. kind is "call" for an assistant reply,
    with its input and cache tokens as size, or "summary" for a compaction marker, with the tokens it summarized and its trigger. Reads
    compaction markers and context sizes only. A subagent's transcript sits deeper and a headless run is no chat, so neither counts.
    `cap` stops each chat's read after that many calls (#1886)."""
    seen: set[str] = set()  # a resumed chat copies earlier lines into its own file, and one reply spans several lines: each id counts once
    for path in sorted(projects.glob("*/*.jsonl")):
        calls = 0
        try:
            if path.stat().st_mtime < since:
                continue
            with path.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if '"compact_boundary"' not in line and '"usage"' not in line:
                        continue
                    try:
                        row = json.loads(line)
                        if row.get("isSidechain") or row.get("entrypoint") == "sdk-cli" \
                                or datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp() < since:
                            continue
                        marker = row.get("type") == "system" and row.get("subtype") == "compact_boundary"
                        if marker:
                            key, size = row.get("uuid"), int(row["compactMetadata"]["preTokens"])
                            kind, trigger = "summary", row["compactMetadata"].get("trigger")
                        elif row.get("type") == "assistant":
                            usage = row["message"]["usage"]
                            key = row["message"].get("id")
                            size = sum(int(usage.get(TOKENS[k]) or 0) for k in ("input", "cache_read", "cache_write"))
                            kind, trigger = "call", None
                        else:
                            continue
                        if key:
                            if key in seen:
                                continue
                            seen.add(key)
                        yield path, row.get("cwd"), kind, size, trigger
                        if kind == "call":
                            calls += 1
                            if cap and calls >= cap:
                                break
                    except (ValueError, KeyError, TypeError, AttributeError):
                        continue
        except OSError:
            continue


def _chat_summaries(projects: Path, since: float) -> tuple[int, int]:
    """(chats summarized automatically, chats that passed LARGE_CONTEXT unsummarized) in lines written after `since`."""
    early, over, summarized = set(), set(), set()  # shortcut: every transcript written since is read on each run, seconds per week of heavy use; save counts when health feels slow
    for path, _, kind, size, trigger in _chat_calls(projects, since):
        if kind == "call" and size > LARGE_CONTEXT:
            over.add(path)
        if kind == "summary":
            summarized.add(path)
        # a summary the user asked for proves nothing about the window
        if kind == "summary" and trigger == "auto" and size <= LARGE_CONTEXT:
            early.add(path)
    over -= summarized  # a chat that was summarized has no missing summary (#1886)
    return len(early), len(over)


def _chat_starts(projects: Path, since: float) -> tuple[list[tuple[int, str | None]], int]:
    """([(first call's tokens, cwd)] for each chat with a call after `since`, chats summarized automatically within EARLY_CALLS calls)."""
    first: dict[Path, tuple[int, str | None]] = {}
    calls: dict[Path, int] = {}
    early = set()
    for path, cwd, kind, size, trigger in _chat_calls(projects, since, EARLY_CALLS + 1):  # a later call or summary changes nothing here (#1886)
        if kind == "call":
            calls[path] = calls.get(path, 0) + 1
            first.setdefault(path, (size, cwd))
        elif trigger == "auto" and calls.get(path, 0) <= EARLY_CALLS:
            early.add(path)
    return list(first.values()), len(early)


def _compact_point(claude_dir: Path) -> int | None:
    """The auto-compact window the user's settings set, else the one install set, in tokens; None when neither is set."""
    value = user_settings(claude_dir).get(AUTO_COMPACT_KEY)
    if isinstance(value, int) and value > 0:
        return value
    return auto_compact_record().get("window")


def _tool_servers(claude_dir: Path, cwds: set[str]) -> list[str]:
    """Names of the tool servers a chat in these folders connects: user-level ones and each folder's own in ~/.claude.json, and each
    folder's .mcp.json. Reads only, and returns names only."""
    def servers(data) -> dict:
        found = data.get("mcpServers") if isinstance(data, dict) else None
        return found if isinstance(found, dict) else {}

    config = _read_json(claude_dir.parent / ".claude.json")
    projects = config.get("projects") if isinstance(config.get("projects"), dict) else {}
    names = set(servers(config))
    for cwd in cwds:
        names |= set(servers(projects.get(cwd)))
        names |= set(servers(_read_json(Path(cwd) / ".mcp.json")))
    return sorted(names)


def _check_chat_start(claude_dir: Path, since: float | None = None) -> tuple[int, int, int]:
    """The median tokens a recent chat starts at, and a warning when it passes START_SHARE of the compact point, with the tool servers
    that load with it (#1756). Prints counts and server names, never chat text."""
    starts, early = _chat_starts(claude_dir / "projects", time.time() - START_WINDOW if since is None else since)
    print("\nChat starts:")
    if not starts:
        print(f"  [INFO] no starting size is measured yet: no local chat in the last {START_WINDOW // 86400} days")
        return 0, 0, 0
    median = int(statistics.median(size for size, _ in starts))
    print(f"  [INFO] the median chat starts at {median:,} tokens over {len(starts)} recent chat(s)")
    if early:
        print(f"  [INFO] {early} chat(s) summarized within their first {EARLY_CALLS} calls")
    point = _compact_point(claude_dir)
    if point is None:
        return 0, 0, 0
    if median <= START_SHARE * point:
        print(f"  [OK] the median start is under {START_SHARE:.0%} of the {point:,}-token auto-compact point")
        return 1, 0, 0
    servers = _tool_servers(claude_dir, {cwd for _, cwd in starts if cwd})
    print(f"  [WARN] the median chat starts at {median:,} tokens, past {START_SHARE:.0%} of the {point:,}-token auto-compact point, "
          f"so it is summarized soon after it starts. Tool servers it connects: {', '.join(servers) or 'none found'}. "
          "To turn one off for a chat, run `/mcp` in that chat and disable it there")
    return 0, 0, 1


def _check_auto_compact(claude_dir: Path) -> tuple[int, int, int]:
    """Once install set the auto-compact window: whether a chat has been summarized since, and a warning that counts the chats that
    passed LARGE_CONTEXT with no summary (#1749). Prints counts, never chat text. A lower window warns with its fix (#1816)."""
    low = low_window(claude_dir)
    if low is not None:
        print("\nChat summaries:")
        print(f"  [WARN] {low_window_note(low)}")
        return 0, 0, 1
    record = auto_compact_record()
    if not record:
        return 0, 0, 0
    print("\nChat summaries:")
    mine = f"{AUTO_COMPACT_KEY} {record['window']}"
    try:
        choices = compaction_choices(claude_dir)
    except (OSError, ValueError):
        print("  [WARN] ~/.claude/settings.json cannot be read, so chat summaries were not checked")
        return 0, 0, 1
    if choices != [mine]:  # shortcut: one model's own window stops the check for every model; count by model when users set them
        print(f"  [INFO] install set {mine}, and what is set now is {', '.join(choices) or 'no window'}, so chat summaries are not checked")
        return 0, 0, 0
    summarized, over = _chat_summaries(claude_dir / "projects", record["at"])
    since = f"since install set {mine} on {date.fromtimestamp(record['at'])}"
    if summarized:
        print(f"  [OK] {summarized} chat(s) summarized automatically {since}")
    elif over:
        print(f"  [INFO] no chat has been summarized early {since}")
    else:
        print(f"  [INFO] no chat has grown long enough to be summarized yet {since}")
    if over:
        print(f"  [WARN] {over} chat(s) passed {LARGE_CONTEXT:,} tokens {since} with no summary. A chat that was already running may need a restart")
    return int(bool(summarized) and not over), 0, int(bool(over))


def missing_job_lines(oc_root: Path = OC_ROOT) -> list[str]:
    """One line per job install schedules that launchd has not loaded, with what stops without it and the command that loads it. Nothing is
    checked off macOS, for a relocated HOME or where install has not linked this checkout, since install loads no job there (#1597)."""
    from lib.cmd_install import install_jobs, real_home
    if not (real_home() and install_linked(oc_root)):
        return []
    return [f"The {job.name} is not loaded, so {job.stops}. Load it with `olivercode {job.command} --schedule`"
            for job in install_jobs() if not launchd.is_removed(job.module.LABEL) and not launchd.loaded(job.module.LABEL)]


def removed_job_lines(oc_root: Path = OC_ROOT) -> list[str]:
    """One line per job the user removed with its unschedule command, with the command that turns it back on. A removed job is not a
    failure, so health and the session start print this line and nothing else for it (#1609)."""
    from lib.cmd_install import install_jobs, real_home
    if not (real_home() and install_linked(oc_root)):
        return []
    return [f"The {job.name} is off, because you removed it. `olivercode {job.command} --schedule` turns it back on"
            for job in install_jobs() if launchd.is_removed(job.module.LABEL)]


def _check_scheduled_jobs(agents: Path | None = None) -> tuple[int, int, int]:
    """Fail for each job install schedules that is not loaded (#1597), and when an OliverCode launchd job runs a python or an olivercode script that is gone. launchd keeps the job and it fails on
    every run, so a worktree removed after its install turns the job off with no error (#1399). Only the first two arguments are
    checked: they are the python and the script, and a later argument may be a path that never had to exist."""
    folder = agents or launchd.agents_dir()
    jobs = sorted(folder.glob("com.olivercode.*.plist"))
    missing = missing_job_lines()
    removed = removed_job_lines()
    if not jobs and not missing and not removed:
        return 0, 0, 0
    gone = []
    for plist_file in jobs:
        args = launchd.job_arguments(plist_file)
        gone += [(plist_file.stem, a) for a in args[:2] if isinstance(a, str) and not Path(a).exists()]
    print("\nScheduled jobs:")
    for line in removed:
        print(f"  [INFO] {line}")
    if not gone and not missing:
        print("  [OK] every OliverCode scheduled job runs a file that exists")
        return 1, 0, 0
    for line in missing:
        print(f"  [FAIL] {line}")
    for label, path in gone:
        print(f"  [FAIL] {label} runs {path}, which does not exist. Reschedule the job from a checkout that exists, or remove it "
              "with its unschedule command")
    return 0, len(gone) + len(missing), 0


# The sources a worktree's commit hooks are built from. A worktree builds them from its own branch, so they are older than
# origin/main once main changes any of these after the worktree branched (#902).
GATE_SOURCES = (".githooks", "core/hooks", "scripts/build-hooks.py", "core/templates/project/pre-commit*",
                "core/templates/project/pre-push", "core/templates/project/commit-msg")


def stale_hook(path: Path, base: str = "origin/main") -> str:
    """Why a worktree's commit hooks predate `base`, or "" when they are current or the worktree has no gates (#902)."""
    if not repo_gates.has_gates(path):
        return ""
    fork = subprocess.run(["git", "-C", str(path), "merge-base", "HEAD", base], capture_output=True, text=True)
    if fork.returncode or not fork.stdout.strip():
        return ""
    changed = subprocess.run(["git", "-C", str(path), "diff", "--name-only", fork.stdout.strip(), base, "--", *GATE_SOURCES],
                             capture_output=True, text=True)
    if changed.returncode or not changed.stdout.strip():
        return ""
    return f"{changed.stdout.split()[0]} changed on {base} after this worktree branched"


def stale_worktree_hooks(worktrees, base: str = "origin/main") -> list[tuple[str, str]]:
    """(path, why) for each worktree whose commit hooks predate `base` (#902)."""
    return [(wt.path, why) for wt in worktrees if (why := stale_hook(wt.path, base))]


def stale_hook_text(path, why: str, base: str = "origin/main") -> str:
    """The one line that names a stale worktree and its fix, shared by `olivercode health` and `olivercode maintain` (#1499)."""
    return (f"{path} runs commit hooks older than {base} ({why}). Rebase it with "
            f"`git -C \"{path}\" rebase {base}`, then run `olivercode worktree fix \"{path}\"`. "
            "Once it is merged, `olivercode clean --apply` removes it")


def _check_worktree_hooks() -> tuple[int, int, int]:
    """Warn on each linked worktree whose commit hooks predate origin/main, and name it with its fix (#902). It warns because every hook change
    leaves each older branch behind on a correct machine. A worktree with no gates says nothing."""
    from lib import placement
    stale = stale_worktree_hooks(placement.worktrees())
    print("\nWorktree hooks:")
    if not stale:
        if subprocess.run(["git", "-C", str(OC_ROOT), "rev-parse", "--verify", "-q", "origin/main"], capture_output=True).returncode:
            # with no origin/main every merge-base fails, so no worktree is named stale and nothing was compared (#1886)
            print("  [WARN] origin/main is not in this checkout, so commit hooks were not compared with it")
            return 0, 0, 1
        print("  [OK] every worktree's commit hooks are current with origin/main")
        return 1, 0, 0
    for path, why in stale:
        print(f"  [WARN] {stale_hook_text(path, why)}")
    return 0, 0, len(stale)


def _check_memory_link(oc_root: Path) -> tuple[int, int, int]:
    """A checkout with no memory or state folder, while the main checkout of its repo has one, names the gap and the command that links it (#1575)."""
    from lib import placement

    main = placement.main_checkout(oc_root)
    gaps = [name for name in ("state", ".claude-optimization/memory") if main and (main / name).is_dir() and not (oc_root / name).exists() and not (oc_root / name).is_symlink()]
    if not gaps:
        print("  [OK] memory and state folders are linked or not needed here")
        return 1, 0, 0
    print(f"  [WARN] {', '.join(gaps)} is missing from {oc_root} and the main checkout {main} holds it (nothing was copied). Run `olivercode install` from this checkout to link it")
    return 0, 0, 1


def _check_memory(oc_root: Path) -> tuple[int, int, int]:
    """The memory files stay within 5,000 words, and an entry that names a gone path is stale.

    Stale entries are listed and never deleted: the owner decides what to drop.
    """
    folder = oc_root / ".claude-optimization" / "memory"
    files = sorted(folder.glob("*.md")) if folder.is_dir() else []
    if not files:
        print("  [INFO] no memory files on this machine, so memory is not checked")
        return 0, 0, 0
    passed = failed = skipped = 0
    words = {f.name: len(f.read_text(encoding="utf-8").split()) for f in files}
    total = sum(words.values())
    if total > 5000:
        failed += 1
        largest = ", ".join(f"{n} ({w})" for n, w in sorted(words.items(), key=lambda x: -x[1])[:3])
        print(f"  [FAIL] memory holds {total} words, over the 5000 budget by {total - 5000}. Largest: {largest}")
    else:
        passed += 1
        print(f"  [OK] memory holds {total} words of 5000")
    stale = []
    for f in files:
        for ref in sorted(set(re.findall(r"`([~\w./-]+/[\w./-]+|[\w-]+\.(?:md|py|sh|json))`", f.read_text(encoding="utf-8")))):
            # A ~/ path names a home path whatever the base, so it is expanded before any join.
            candidates = [Path(ref).expanduser()] if ref.startswith("~") else [base / ref for base in (oc_root, Path.home())]
            if not any(c.exists() for c in candidates):
                stale.append(f"{f.name}: {ref}")
    if stale:
        skipped += 1
        print("  [WARN] stale memory entries name a path that is gone from here (nothing was deleted):")
        for line in stale[:10]:
            print(f"         {line}")
    else:
        passed += 1
        print("  [OK] no memory entry names a missing path")
    return passed, failed, skipped


def _check_commits_behind(oc_root: Path) -> tuple[int, int, int]:
    """Print how many commits this checkout is behind upstream/main (origin/main on a clone) and their one-line log.

    Reads only refs already fetched, so health stays offline. A checkout with neither remote ref has nothing to compare.
    """
    for ref in ("upstream/main", "origin/main"):
        done = subprocess.run(["git", "-C", str(oc_root), "log", "--oneline", f"HEAD..{ref}"], capture_output=True, text=True)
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
    return 0, 0, 1


SUITE_STALE_DAYS = 2


def role_line() -> str:
    """The line install and health print: a maintainer's settings name an engineBranch, and any other install is a user's (#1596)."""
    if branch := setting("engineBranch"):
        return f"This install is a maintainer: engineBranch is {branch}, so maintain tests OliverCode and a drain files its faults"
    return "This install is a user: no engineBranch is set, so maintain neither tests OliverCode nor files its faults"


def suite_record_path() -> Path:
    """Where the daily job writes the clean-clone suite's record (maintain.check_suite)."""
    return failure_log.home() / "clean-clone-suite.json"


def _check_clean_clone_suite(record: Path | None = None, now: float | None = None, head: str | None = None) -> tuple[int, int, int]:
    """The clean-clone suite must have passed on a commit within two days (#977). A failed record names its failing modules, and a
    stale one means the daily job has not run. A machine with no record yet is skipped, since the job has not run there. A record
    for a commit other than this checkout's says nothing about the installed version, so it is named and not counted (#1283).
    A user's install runs no suite, so it is asked for no result (#1596)."""
    if not setting("engineBranch"):
        return 0, 0, 0
    print("\nClean-clone suite:")
    path = record or suite_record_path()
    if not path.is_file():
        print("  [INFO] no clean-clone run recorded yet; the daily job runs it")
        return 0, 0, 0
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except (OSError, ValueError):
        print(f"  [FAIL] {path} does not parse; run `olivercode maintain --fix` to rewrite it")
        return 0, 1, 0
    commit = data.get("commit") or "unknown"
    here = gitfiles.out(OC_ROOT, "rev-parse", "HEAD").strip() if head is None else head
    if here and commit != "unknown" and commit != here:
        print(f"  [INFO] the saved clean-clone result is for commit {commit[:8]} and this checkout is at {here[:8]}, so it is not counted; the daily job records a new one")
        return 0, 0, 1
    if data.get("exit"):
        print(f"  [FAIL] the clean-clone suite failed on commit {commit}: {', '.join(data.get('failed') or ['no module was named'])}")
        return 0, 1, 0
    age = ((time.time() if now is None else now) - data.get("at", 0)) / 86400
    if age > SUITE_STALE_DAYS:
        print(f"  [FAIL] the clean-clone suite last ran {age:.1f} days ago on commit {commit}; run `olivercode maintain --fix` or check the daily job")
        return 0, 1, 0
    print(f"  [OK] the clean-clone suite passed on commit {commit}: {data.get('tests', 0)} tests, {age:.1f} days ago")
    return 1, 0, 0


STATE_KEYS = ("stateEntries", "stateBytes", "stateLogBytes")
MIB = 1024 * 1024
GIB = 1024 * MIB
TEMP_LINE = "temp folder "  # each temp folder line starts with it, so maintain can tell its warnings from the others (#1638)


def state_limits(root: Path | None = None) -> dict:
    """The state folder's ceilings in docs/LIMITS.json (#997). A key the file lacks reads as None, which switches its check off."""
    try:
        data = json.loads(((root or OC_ROOT) / LIMITS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}
    return {key: data.get(key) for key in STATE_KEYS}


def folder_bytes(home: Path) -> int:
    """The bytes under a folder, with links left out so a link to a large file elsewhere is not counted here. `backups` is left out
    because those are kept on purpose and `maintain --fix` never clears them."""
    total = 0
    for dirpath, dirs, files in os.walk(home):
        if Path(dirpath) == home:
            dirs[:] = [d for d in dirs if d != "backups"]
        for name in files:
            full = os.path.join(dirpath, name)
            if not os.path.islink(full):
                total += os.path.getsize(full)
    return total


def _check_state_folder(home: Path | None = None, limits: dict | None = None, hint: bool = True) -> tuple[int, int, int]:
    """The OliverCode home holds no more entries or bytes than docs/LIMITS.json allows (#997). Over a limit it fails and names the
    nightly job, `maintain --fix`, which clears the locks, dead output and oversized logs that grow the folder. The daily run is that job, so it passes `hint` False."""
    print("\nState folder:")
    home = home or failure_log.home()
    limits = state_limits() if limits is None else limits
    entries = len(list(home.iterdir())) if home.is_dir() else 0
    size = folder_bytes(home)
    text = f"{home} holds {entries} entries and {size / MIB:.1f} MB outside backups"
    over = []
    if limits["stateEntries"] is not None and entries > limits["stateEntries"]:
        over.append(f"{entries} entries against a limit of {limits['stateEntries']}")
    if limits["stateBytes"] is not None and size > limits["stateBytes"]:
        over.append(f"{size / MIB:.1f} MB against a limit of {limits['stateBytes'] / MIB:.1f} MB")
    if over:
        print(f"  [FAIL] {text}, over the limit in docs/LIMITS.json: {'; '.join(over)}"
              + (". Run `olivercode maintain --fix` to clear what is not live" if hint else "."))
        return 0, 1, 0
    print(f"  [OK] {text}, within the limit in docs/LIMITS.json")
    return 1, 0, 0


def _check_temp_folder(*bases: str) -> tuple[int, int, int]:
    """The entries and bytes of /tmp, which holds the run folders, and of the user temp folder, one line each with its most common name prefixes.
    Over run_scope's TEMP_ENTRIES or TEMP_BYTES a line warns. `bases` names other folders to read (#1617, #1638)."""
    print("\nTemp folders:")
    folders = {os.path.realpath(f): f for f in bases or (run_scope.BASE, run_scope.user_temp())}.values()  # off macOS both can be one folder
    warned = 0
    for where in folders:
        entries, size, prefixes = run_scope.temp_folder(where)
        common = ", ".join(f"{name} ({n})" for name, n in prefixes) or "none"
        text = f"{TEMP_LINE}{where} holds {entries} entries and {size / GIB:.1f} GB; most common prefixes: {common}"
        if entries > run_scope.TEMP_ENTRIES or size > run_scope.TEMP_BYTES:
            warned += 1
            print(f"  [WARN] {text}, past {run_scope.TEMP_ENTRIES} entries or {run_scope.TEMP_BYTES // GIB} GB. `olivercode maintain --fix` removes "
                  "old run folders and old test leftovers, and the other entries are yours to clear")
        else:
            print(f"  [OK] {text}")
    return len(folders) - warned, 0, warned


COMMIT_HOOKS = ("pre-commit", "pre-push", "commit-msg")


def hook_drift(repo: Path, ref: str = "origin/main") -> list[str]:
    """One line for each commit hook that `ref` holds and the checkout deleted or edits, or that a checkout behind `ref` left
    different (#1753). The hook or its core/templates source is compared, so uncommitted edits and a stale checkout both show.
    A commit on this branch that `ref` lacks is named as committed, not as a stale checkout (#1886)."""
    def git_code(*args: str) -> int:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True).returncode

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


def stopped_hook(repo: Path, oc_root: Path = OC_ROOT, private: bool = False, templates: Path | None = None) -> str:
    """Why git runs none of the repo's commit gates, or the commit hooks that differ from origin/main, or "" when both are right.
    A repo that runs its own hooks folder passes."""
    if repo_profiles.own_hooks_path(repo):
        return ""
    if repo.resolve() == oc_root.resolve():
        # The engine's hooks are symlinks into core/templates, which hook_problems cannot compare, so only the gate is read here.
        problems = [repo_gates.gate_problem(repo)]
    else:
        problems = repo_gates.hook_problems(repo, templates or repo_gates.hook_templates(oc_root), private)
    return "; ".join([p for p in problems if p] + hook_drift(repo))


def install_linked(oc_root: Path) -> bool:
    """True when ~/.claude/CLAUDE.md links to this checkout, so install ran on this machine."""
    claude_md = _claude_dir() / "CLAUDE.md"
    return claude_md.is_symlink() and claude_md.resolve() == (oc_root / "CLAUDE.md").resolve()


# Each credential path git must ignore, with the .gitignore pattern the fix adds for it.
IGNORE_SAMPLES = {".env.local": ".env.local", ".env": ".env", "credentials.pem": "*.pem", "private.key": "*.key", ".secrets/token": ".secrets/*"}
EXCEPTION_LINE = re.compile(r"^- (?P<id>[a-z-]+): (?P<reason>\S.*?)\.? Expires (?P<expires>\d{4}-\d{2}-\d{2})\s*$")


def contract_exceptions(repo: Path, today: date | None = None) -> dict[str, str]:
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
        if expires >= (today or date.today()):
            granted[match["id"]] = f"{match['reason']} (expires {expires})"
    return granted


class Gap(NamedTuple):
    requirement: str
    why: str
    fix: str
    paths: tuple[str, ...]  # the repo's files that miss the requirement
    needs: tuple[str, ...] = ()  # managed-files: OliverCode's source of each path. ignore: the patterns .gitignore lacks
    warn: bool = False  # a skipped check (origin unreachable): printed as WARN, passes nothing and files no repair story


CODE_SUFFIXES = (".py", ".js", ".mjs", ".ts", ".tsx", ".sh", ".swift", ".go", ".rs", ".rb", ".java", ".kt")
TEST_NAME = re.compile(r"(^|/)(tests?|__tests__)/|(^|/)test_[^/]*$|\.(test|spec)\.[a-z]+$|_(test|spec)\.[a-z]+$|Tests?\.(java|kt)$")


def _tests_gap(repo: Path) -> Gap | None:
    """The gap when a repo with code tracks no test file (#1833, the check conform ran before #1286)."""
    tracked = gitfiles.tracked_files(repo)
    if any(f.endswith(CODE_SUFFIXES) and not TEST_NAME.search(f) for f in tracked) and not any(TEST_NAME.search(f) for f in tracked):
        return Gap("tests", "the repo has code and no tracked test file", f"add a test for the code that matters most to {repo.name}", ())
    return None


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
        elif gitfiles.run(repo, "merge-base", "--is-ancestor", sha, f"origin/{default}").returncode:
            state = f"not safe to delete: it has commits not on {default}"
        elif placement.prunable_remote(repo, name):
            state = f"safe to delete: merged into {default}"
        else:
            state = f"not safe to delete: merged into {default}, and clean keeps it"
        others.append(f"{name} ({state})")
    if not others:
        return None
    return Gap("branches", f"origin has branches besides {default}: " + "; ".join(others),
               "olivercode clean --apply deletes the merged story/* branches with no open pull request; delete the rest with git push origin --delete <branch>", ())


def _file_gaps(repo: Path, oc_root: Path) -> list[Gap]:
    """One Gap for each file requirement in docs/CONTRACT.md the repo misses. It only reads."""
    from lib import agent_loop, policy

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
    command = agent_loop.validation_command(repo)
    claude = repo / "CLAUDE.md"
    if command is None:
        gaps.append(Gap("validation", "it has no validation command", bootstrap, ("scripts/validate.sh",)))
    else:
        run = " ".join(command)
        if not claude.is_file() or run.removeprefix("bash ") not in claude.read_text(encoding="utf-8", errors="ignore"):
            line = shlex.quote(f"Run `{run}` before every commit.")
            gaps.append(Gap("validation", f"CLAUDE.md does not name `{run}`", f"printf '%s\\n' '' {line} >> {shlex.quote(str(claude))}", ("CLAUDE.md",)))
    manifest = json.loads((oc_root / "shared" / "project-bootstrap-manifest.json").read_text(encoding="utf-8"))
    changed = [(entry["target"], entry["source"]) for entry in manifest["templatedFiles"]
               if entry["mode"] == "strict" and not entry["target"].startswith(".githooks/")  # the hooks requirement reads those
               and wanted(repo, entry)  # a file the repo cannot use is not asked for
               and not ((repo / entry["target"]).is_file() and (repo / entry["target"]).read_bytes() == (oc_root / entry["source"]).read_bytes())]
    if changed:
        targets, sources = zip(*changed)
        gaps.append(Gap("managed-files", f"missing or changed: {', '.join(targets)}", bootstrap, targets, sources))
    if not (repo / policy.POLICY_FILE).is_file():
        gaps.append(Gap("permission-policy", f"no {policy.POLICY_FILE}, so no command or path is limited", f"olivercode policy init {quoted}",
                        (policy.POLICY_FILE,)))
    gaps += [gap for gap in (_tests_gap(repo), _branches_gap(repo)) if gap]
    return gaps


def _read_github(stop: dict, requirement: str, read) -> Gap | None:
    """What `read()` finds for one requirement, or a skipped Gap once GitHub is on hold or a read has failed (#1834). The first
    failure sets stop["why"], so no later GitHub read is made in the run."""
    if not stop["why"]:
        try:
            return read()
        except (OSError, ValueError, KeyError, SystemExit, subprocess.SubprocessError) as exc:
            from lib import gh_budget
            if gh_budget.is_limit(str(exc)):  # a rate limit holds later calls too, so the hold is recorded (#1886)
                gh_budget.note_limit(who="health", resources=gh_budget.limit_resources("gh", str(exc)))
            stop["why"] = f"the GitHub read failed ({exc})"
    return Gap(requirement, f"{stop['why']}, so the check is skipped", "run olivercode health again once GitHub answers", (), warn=True)


def _github_gaps(repo: Path, stop: dict) -> list[Gap]:
    """The board and delete-on-merge gaps of one repo, each read from GitHub now (#1834). It only reads: the owner changes a board
    with `olivercode backlog-setup` and a setting with the command the gap names, and no repair story is filed for either."""
    from lib import backlog_setup
    from lib.local_config import backlog_config, has_backlog_config

    def board() -> Gap | None:
        config = backlog_config(repo)
        kanban = backlog_setup.kanban
        problems = kanban.check_baseline(kanban.read_fields_from_gh(config), kanban.load_baseline(), config)
        if not problems:
            return None
        return Gap("board", "; ".join(problems), f"olivercode backlog-setup {shlex.quote(str(repo))} --apply", ())

    def merge(owner: str, name: str) -> Gap | None:
        done = subprocess.run(["gh", "api", f"repos/{owner}/{name}", "--jq", ".delete_branch_on_merge"],
                              capture_output=True, text=True, timeout=30)
        if done.returncode or done.stdout.strip() not in ("true", "false"):
            raise ValueError(done.stderr.strip() or "gh api gave no setting")
        if done.stdout.strip() == "true":
            return None
        return Gap("delete-on-merge", "GitHub keeps the branch of a merged pull request", f"gh repo edit {owner}/{name} --delete-branch-on-merge", ())

    gaps = []
    if has_backlog_config(repo):
        gaps.append(_read_github(stop, "board", board))
    origin = backlog_setup.origin_owner_name(repo)
    if origin:
        gaps.append(_read_github(stop, "delete-on-merge", lambda: merge(*origin)))
    return [gap for gap in gaps if gap is not None]


def _check_standards(oc_root: Path, private: dict[str, Path], today: date | None = None) -> tuple[int, int, int]:
    """One line for each requirement of docs/CONTRACT.md an adopted repo misses, naming the repo, the requirement and the fix (#1600).

    An adopted repo holds QUALITY_BASELINE.md and sits under repoRoot or in privateRepos. A repo without the file gets one
    information line. OliverCode itself is checked for stopped hooks (#1286). A recorded exception that has not expired prints
    as an exception. Only the files a repo holds now are read, so no past commit or story counts, and no repo is changed.
    """
    from lib import cmd_fleet, cmd_repo, gh_budget, placement
    from lib.backlog_setup import origin_owner_name

    print("\nRepo standards (docs/CONTRACT.md):")
    linked = install_linked(oc_root)
    passed = failed = 0
    skipped = int(not linked)
    if not linked:
        print("  [WARN] install has not linked this checkout on this machine, so commit hooks are not checked")
    github = {"why": "GitHub is on a rate-limit hold" if gh_budget.blocked_until() else ""}  # a held run makes no GitHub read (#1834)
    templates = repo_gates.hook_templates(oc_root) if linked else None
    listed = {path.resolve() for path in private.values()}
    found = [(path.name, path) for path in cmd_fleet._repos_under_root(oc_root)
             if path.resolve() not in listed and not placement.is_worktree(path)]
    for name, path in [(oc_root.name, oc_root), *private.items(), *found]:
        engine = path.resolve() == oc_root.resolve()
        if not (path / ".git").exists() or (engine and not linked):
            continue
        if not engine:
            if placement.belongs_to_other_device(name, repo_state.origin(path)):
                continue
            if not (path / "QUALITY_BASELINE.md").is_file():
                print(f"  [INFO] {name}: no QUALITY_BASELINE.md, so it has not adopted the standards and nothing is checked")
                continue
            if repo_state.skipped(name, path):
                continue
        gaps = [] if engine else [(*gap[:3], gap.warn) for gap in _file_gaps(path, oc_root) + _github_gaps(path, github)]
        if linked:
            # The variant sync-hooks would deploy: GitHub is asked only when an unlisted repo fails the public one.
            is_private = not engine and (path.resolve() in listed or bool(
                stopped_hook(path, oc_root, False, templates) and cmd_repo.repo_visibility(origin_owner_name(path))[0] == "private"))
            why = stopped_hook(path, oc_root, is_private, templates)
            if why:
                fix = repo_gates.fix_command(path) if engine else f"olivercode sync-hooks {shlex.quote(str(path))} --commit --story N"
                # Git runs the files on disk, so current hooks that are only uncommitted still run every gate. A hook that differs
                # from origin/main is never current: it fails (#1753).
                current = not engine and not repo_gates.hook_problems(path, templates, is_private, committed=False) and not hook_drift(path)
                gaps.append(("hooks", why, fix, current))
        granted = contract_exceptions(path, today)
        for requirement, why, fix, warn in gaps:
            if requirement in granted:
                print(f"  [EXCEPTION] {name}: {requirement}: {granted[requirement]}")
                continue
            print(f"  [{'WARN' if warn else 'FAIL'}] {name}: {requirement}: {why}. Fix: {fix}")
            skipped += warn
            failed += not warn
        passed += not gaps
    if passed and not failed:
        print(f"  [OK] {passed} repo(s) miss no standard that health checks")
    return passed, failed, skipped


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


def _gh_auth_status() -> subprocess.CompletedProcess:
    return subprocess.run(["gh", "auth", "status"], capture_output=True, text=True, timeout=30)


def _check_gh_version(problem=gh_problem) -> tuple[int, int, int]:
    """The `gh` a shell finds must meet MIN_GH, because the commands that read issues and comments page the REST API with `--paginate --slurp`."""
    print("\nGitHub CLI version:")
    old = problem()
    if old:
        print(f"  [FAIL] {old}")
        return 0, 1, 0
    print("  [OK] gh is new enough, or not installed (its own check reports that)")
    return 1, 0, 0


def _check_gh_auth(runner=None) -> tuple[int, int, int]:
    """`gh` must be signed in, because the backlog skill and the board checks all run through it.

    Health must exit 0 on a clone with no local context (docs/SETUP.md), so a missing gh and a signed-out gh
    are both warnings. The signed-out row names the fix. `runner` stands in for
    `gh auth status` in tests, so no check here makes a live call.
    """
    print("\nGitHub CLI:")
    try:
        result = (runner or _gh_auth_status)()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        print("  [WARN] gh is not installed or did not answer, so its sign-in was not checked. Install it from https://cli.github.com")
        return 0, 0, 1
    if result.returncode == 0:
        scopes = _scopes(result)
        if scopes is None:
            print("  [WARN] gh is signed in and lists no token scopes, as with a fine-grained token, so its project scope is unknown")
            return 0, 0, 1
        if {"project", "repo"} - scopes:
            print("  [FAIL] gh is signed in without the repo and project scopes, so repos and the board cannot be reached. Run: gh auth refresh -s project,repo")
            return 0, 1, 0
        print("  [OK] gh is signed in with the repo and project scopes")
        return 1, 0, 0
    print("  [WARN] gh is signed out, so the backlog and board checks cannot reach GitHub. Run: gh auth login")
    return 0, 0, 1


def _scopes(result) -> set[str] | None:
    """The token scopes `gh auth status` lists, or None when it prints no scopes line, so they are unknown. It reads the token's own record,
    so no GraphQL point is spent (#994)."""
    text = f"{result.stdout or ''}{result.stderr or ''}"
    found = re.search(r"Token scopes:\s*(.+)", text)
    return set(re.findall(r"'([^']+)'", found.group(1))) if found else None


def gh_ready() -> str:
    """"" when gh is installed, signed in and holds the repo and project scopes, else the one line that names the fix (#994)."""
    try:
        result = _gh_auth_status()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return "gh is not installed or did not answer. Install it from https://cli.github.com, then run: gh auth login"
    if result.returncode:
        return "gh is not signed in. Run: gh auth login, then gh auth refresh -s project"
    scopes = _scopes(result)
    if scopes is not None and {"project", "repo"} - scopes:
        return "gh is signed in without the repo and project scopes. Run: gh auth refresh -s project,repo"
    return ""


SLEEP_FIX = ("In System Settings, open Battery or Energy and turn off sleep on power adapter, "
             "or run `caffeinate -dimsu` in a terminal before leaving")


def sleep_warning(pmset_text: str) -> str | None:
    """The one plain line naming the fix when `pmset -g` shows a sleep that would stop a session, else None.

    Only system sleep counts, when its timer is above 0 minutes: a dark display stops no process. A system sleep that
    powerd reports as prevented by caffeinate holds the machine awake, so it does not count.
    """
    for line in pmset_text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "sleep" and parts[1].isdigit() and int(parts[1]) > 0 and "caffeinate" not in line:
            return f"This Mac would stop work on system sleep. {SLEEP_FIX}"
    return None


def _pmset_text() -> str:
    return subprocess.run(["pmset", "-g"], capture_output=True, text=True, timeout=15).stdout


def _check_sleep(runner=None, system: str | None = None) -> tuple[int, int, int]:
    """Warn, never fail, when a sleep setting would stop a session. Skips on a host that is not macOS.

    `runner` stands in for `pmset -g` in tests, so no check here reads the live machine.
    """
    print("\nSleep settings:")
    if (system or sys.platform) != "darwin":
        print("  [INFO] not macOS, so sleep settings were not checked")
        return 0, 0, 0
    try:
        text = (runner or _pmset_text)()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        print("  [WARN] pmset did not answer, so sleep settings were not checked")
        return 0, 0, 1
    warning = sleep_warning(text)
    if warning:
        print(f"  [WARN] {warning}")
        return 0, 0, 1
    print("  [OK] no sleep setting would stop work")
    return 1, 0, 0


CLAUDE_PS_FIELDS = "pid=,etime=,user=,rss=,comm="


def long_claude_processes(ps_text: str, user: str | None = None) -> list[tuple[str, str, int]]:
    """(pid, running time, resident KB) for each claude process of this user that has run for a day or more, from
    `ps -axo pid=,etime=,user=,rss=,comm=` text. Another account's processes are not this user's to report (#1618)."""
    user = user or getpass.getuser()
    out = []
    for line in ps_text.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 5 or "-" not in parts[1] or parts[2] != user or not parts[3].isdigit() or Path(parts[4]).name != "claude":
            continue
        out.append((parts[0], parts[1], int(parts[3])))
    return out


def _memory(kb: int) -> str:
    mb = kb / 1024
    return f"{mb / 1024:.1f} GB" if mb >= 1024 else f"{mb:.0f} MB"


def _ps_text() -> str:
    return subprocess.run(["ps", "-axo", CLAUDE_PS_FIELDS], capture_output=True, text=True, timeout=20, check=True).stdout


# `top` prints a process's footprint, which counts the compressed and swapped pages that a resident size leaves out (#1637).
TOP_ROW = re.compile(r"^(\d+)\*?[ \t]+(\d+(?:\.\d+)?)([BKMGT])[+-]?[ \t]*$", re.M)
UNIT_KB = {"B": 1 / 1024, "K": 1, "M": 1024, "G": 1024 ** 2, "T": 1024 ** 3}


def _top_text() -> str:
    return subprocess.run(["top", "-l", "1", "-stats", "pid,mem"], capture_output=True, text=True, timeout=30, check=True).stdout


def footprints(runner=None) -> dict[int, int] | None:
    """pid -> footprint in KB for every account's processes, from one `top` sample, or None when it cannot be read."""
    try:
        text = (runner or _top_text)()
    except (OSError, subprocess.SubprocessError):
        return None
    return {int(pid): int(float(n) * UNIT_KB[unit]) for pid, n, unit in TOP_ROW.findall(text)} or None


def _check_long_claude(runner=None, user: str | None = None, top=None) -> tuple[int, int, int]:
    """Warn, never fail, with one line for the Claude processes of this user that have run for a day or more: their count, their
    memory and each process id with its running time and memory. Memory is the footprint, or the resident size when that read
    fails, and the line says which (#1637). Ends no process and changes no thread (#1618).

    `runner` stands in for `ps` and `top` for `top` in tests, so no check here reads the live machine.
    """
    print("\nClaude processes:")
    try:
        text = (runner or _ps_text)()
    except (OSError, subprocess.SubprocessError):
        print("  [WARN] the process list did not answer, so Claude processes were not checked")
        return 0, 0, 1
    found = long_claude_processes(text, user)
    if not found:
        print("  [OK] no Claude process of yours has run for a day")
        return 1, 0, 0
    sizes = footprints(top)
    if sizes is not None and all(int(pid) in sizes for pid, _, _ in found):
        found = [(pid, etime, sizes[int(pid)]) for pid, etime, _ in found]
        measure = "Figures are footprints, with compressed and swapped memory included"
    else:
        measure = "Figures are resident sizes, which leave out compressed and swapped memory, because the footprint read failed"
    total = sum(kb for _, _, kb in found)
    rows = "\n    ".join(f"process {pid} has run {etime}, using {_memory(kb)}" for pid, etime, kb in found)
    print(f"  [WARN] {len(found)} Claude process(es) of yours have run for a day or more, using {_memory(total)} in total. {measure}. "
          f"Archive finished threads in the app to close them; OliverCode ends none of them.\n    {rows}")
    return 0, 0, 1


PRESSURE = {1: "normal", 2: "warning", 4: "critical"}  # kern.memorystatus_vm_pressure_level
LOW = 2
PROCESS_LIMIT_KB = 4 * 1024 ** 2  # shortcut: a large program on a large computer can pass it, raise it when one warns for no reason
LARGEST = 5
SERVICE_FOLDERS = ("/System/Library/", "/usr/libexec/", "/usr/sbin/", "/sbin/")
RESTART = "restart the computer, which also ends a heads down run"
RESTART_REQUIRED = "A restart of the computer is required"  # starts the one warning of memory_report that a restart cannot be avoided (#2157)
SWAP_FULL = 0.9  # a restart is required once swap is used past this share


def _sysctl_text() -> str:
    # By full path: the daily job's PATH (launchd.job_path) has no /usr/sbin, and plists already installed keep it.
    return subprocess.run(["/usr/sbin/sysctl", "kern.memorystatus_vm_pressure_level", "vm.swapusage", "hw.memsize"],
                          capture_output=True, text=True, timeout=15, check=True).stdout


def _read_memory(runner=None) -> tuple[int | None, str, int, float]:
    """(pressure level, swap in use, the computer's memory in KB, the share of swap used). What cannot be read is None, "", 0 or 0.0."""
    try:
        text = (runner or _sysctl_text)()
    except (OSError, subprocess.SubprocessError):
        return None, "", 0, 0.0
    level = re.search(r"^kern\.memorystatus_vm_pressure_level:\s*(\d+)", text, re.M)
    swap = re.search(r"^vm\.swapusage:.*?total = (\d+(?:\.\d+)?)([KMGT]).*?used = (\d+(?:\.\d+)?)([KMGT])", text, re.M)
    size = re.search(r"^hw\.memsize:\s*(\d+)", text, re.M)
    used = float(swap[3]) * UNIT_KB[swap[4]] if swap else 0
    whole = float(swap[1]) * UNIT_KB[swap[2]] if swap else 0
    return (int(level[1]) if level else None, _memory(int(used)) if swap else "", int(size[1]) // 1024 if size else 0,
            used / whole if whole else 0.0)


def memory_pressure(runner=None) -> tuple[int | None, str, int]:
    """(pressure level, swap in use, the computer's memory in KB). What cannot be read is None, "" or 0."""
    return _read_memory(runner)[:3]


def restart_text(warnings: list[str]) -> str:
    """The warning that says a restart is required, or "" when `warnings` has none."""
    return next((w for w in warnings if w.startswith(RESTART_REQUIRED)), "")


def pressure_text(level: int | None, swap: str) -> str:
    name = "unreadable" if level is None else PRESSURE.get(level, f"level {level}")
    return f"memory pressure {name} with swap in use {swap or 'unreadable'}"


def _names_text() -> str:
    return subprocess.run(["ps", "-axww", "-o", "pid=,rss=,comm="], capture_output=True, text=True, errors="replace",
                          timeout=20, check=True).stdout


def _program_name(comm: str) -> str:
    """The base name of `comm`, which is a program's path or the title it gave itself. A title can hold a command line, so
    only its first word is kept."""
    whole = comm.startswith("/") and (" " not in comm or os.path.exists(comm))
    return Path(comm if whole else comm.split()[0]).name.rstrip(":")


def _pid_path(pid: int) -> str:
    """The path of a process's program, for one `ps` names without a path. "" when macOS does not say."""
    buf = ctypes.create_string_buffer(4096)
    try:
        length = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath(pid, buf, len(buf))
    except (OSError, AttributeError):
        return ""
    return buf.value.decode(errors="replace") if length > 0 else ""


def _work_in_progress() -> tuple[dict[int, str], set[int]] | None:
    """(the work each process is part of, every process listed), or None when the list cannot be read. A process is part of work
    when session_reap's work rule matches it, when it runs under a match or when it started one. No land lock is tested."""
    from lib import session_reap
    try:
        rows, run = session_reap.table(), session_reap.commands()
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if not rows or not run:
        return None
    marked: dict[int, str] = {}
    for pid, (parent, _, program) in rows.items():
        why = session_reap.work(program, run.get(pid, ""))
        if not why or why == "a Claude session":  # every chat is one: a chat is in use only through what it runs or what runs it
            continue
        part, starters = session_reap.tree({pid}, rows), set()
        while parent > 1 and parent in rows and parent not in starters:  # process 1 starts everything
            starters.add(parent)
            parent = rows[parent][0]
        for member in part | starters:
            marked.setdefault(member, why)
    return marked, set(rows)


def _in_use(pid: int, work) -> str:
    """"" when closing the process ends no work that is known, else its mark."""
    if work is None or (pid and pid not in work[1]):  # process 0, the kernel, is in no `ps` list
        return "unknown whether in use"
    return f"in use by {work[0][pid]}" if pid in work[0] else ""


def memory_report(system: str | None = None, sysctl=None, top=None, ps=None) -> tuple[list[str], list[str]]:
    """(each warning of low memory or of one process over the limit, each note on what could not be read). A warning's first line
    names its processes, and low memory lists suggested actions under it. It reads only, ends no process and prints no command
    line. Empty off macOS. `sysctl`, `top` and `ps` stand in for those commands in tests (#1637)."""
    if (system or sys.platform) != "darwin":
        return [], []
    level, swap, total, used = _read_memory(sysctl)
    sizes = footprints(top)
    try:
        listed = [line.split(None, 2) for line in (ps or _names_text)().splitlines()]
    except (OSError, subprocess.SubprocessError):
        listed = []
    listed = {int(r[0]): (int(r[1]), r[2].strip()) for r in listed if len(r) == 3 and r[0].isdigit() and r[1].isdigit()}
    resident = sizes is None
    if resident:
        sizes = {pid: kb for pid, (kb, _) in listed.items()}
    ranked = sorted(sizes.items(), key=lambda item: (-item[1], item[0]))
    half = 0 < total // 2 < PROCESS_LIMIT_KB
    limit = total // 2 if half else PROCESS_LIMIT_KB
    over = [(pid, kb) for pid, kb in ranked if kb > limit]
    low = level is not None and level >= LOW

    def label(pid: int) -> str:
        comm = listed.get(pid, (0, "" if pid else "kernel_task"))[1]
        return f"{_program_name(comm)} (process {pid})" if comm else f"process {pid}"

    def service(pid: int) -> bool:
        comm = listed.get(pid, (0, ""))[1]
        return not pid or (comm if comm.startswith("/") else _pid_path(pid)).startswith(SERVICE_FOLDERS)

    bound = f"half of the computer's {_memory(total)}" if half else _memory(PROCESS_LIMIT_KB)
    work = _work_in_progress() if low or over else None
    if not listed:
        work = None
    unknown = ". Whether work is in progress is unknown, so wait until any running work ends before restarting"
    wait = ". Wait until that work ends before restarting" if work and work[0] else "" if work else unknown
    measure = "resident size, because the footprint read failed" if resident else "footprint"

    def restart(mark: str) -> str:
        return f"{RESTART}. How much memory a restart returns is unknown{wait or (unknown if mark else '')}"

    warnings = []
    if low:
        top_rows = ranked[:LARGEST]
        named = ", ".join(f"{label(pid)} {_memory(kb)}" for pid, kb in top_rows) or "the processes could not be read"
        lines = [f"memory is low: {pressure_text(level, swap)}. Largest by {measure}: {named}"]
        if top_rows:
            lines.append("Suggested actions, largest first. OliverCode performs none of them:")
        for pid, kb in top_rows:
            mark = _in_use(pid, work)
            if service(pid):
                action = f"{mark}; {restart(mark)}" if mark else restart(mark)
            else:
                action = f"{mark}, leave it running" if mark else "quit and reopen it"
            lines.append(f"- {label(pid)} holds up to {_memory(kb)}: {action}")
        warnings.append("\n    ".join(lines))
    for pid, kb in over:
        mark = _in_use(pid, work)
        if service(pid):
            fix = f"Fix: {RESTART}, since it is a system service{wait or (unknown if mark else '')}"
        elif mark:
            fix = f"It is {mark}, so leave it running until its work ends"
        else:
            fix = "Fix: quit and reopen it"
        warnings.append(f"{label(pid)} holds {_memory(kb)} by {measure}, more than {bound}. {fix}. OliverCode ends no process")
    if low and used > SWAP_FULL and (big := next(((pid, kb) for pid, kb in over if service(pid)), None)):
        warnings.insert(0, f"{RESTART_REQUIRED}: {label(big[0])}, a system service, holds {_memory(big[1])} by {measure}, more than {bound}, and swap in use "
                           f"is {swap}, {used:.0%} of it. Stop any run first, since a restart ends it. OliverCode ends no process")
    notes = []
    if level is None:
        notes.append("memory pressure could not be read")
    if not ranked:
        notes.append("the processes could not be read, so none was checked against the limit")
    elif resident and not warnings:
        notes.append("the footprint read failed, so processes were checked by resident size, which leaves out compressed and swapped memory")
    return warnings, notes


def _check_pressure(system: str | None = None, sysctl=None, top=None, ps=None) -> tuple[int, int, int]:
    """Warn, never fail, when macOS reports memory pressure or one process holds too much (`memory_report`, #1637)."""
    print("\nComputer memory:")
    if (system or sys.platform) != "darwin":
        print("  [INFO] not macOS, so memory pressure was not checked")
        return 0, 0, 0
    warnings, notes = memory_report(system, sysctl, top, ps)
    for text in warnings + notes:
        print(f"  [WARN] {text}")
    if warnings or notes:
        return 0, 0, len(warnings) + len(notes)
    print("  [OK] memory pressure is normal and no process holds too much")
    return 1, 0, 0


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
