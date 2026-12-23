#!/usr/bin/env python3
"""Claude Code PreToolUse hook (Bash, Edit, Write, MultiEdit, NotebookEdit, Agent, Task, Monitor, Skill): the PreToolUse guards in one process.

One hook parses the input once per tool call and asks each guard in turn: commit_guard (a commit that would skip the repo's gates),
archived_guard (a commit or push in a repo GitHub archived), memory_guard (a memory write that states a rule), placement_guard (a clone or worktree outside its home), main_checkout (an edit or commit in a fleet repo's main checkout), policy_guard (the repo's policy.json) and gh_guard
(the shared GitHub budget), reset_guard (a `git reset --hard` in a main checkout or a tree with uncommitted changes), suite_guard, defined here (a headless builder running the full suite), model_guard (a subagent on a model other than Sonnet that the owner never named), watch_guard (a watch that wakes a session on every drain event) and helper_guard, defined here (a chat's forked helper, a helper on a busy computer or one past the chat's limit).  A deny from any guard wins over an ask. When no guard has an opinion, model_guard may allow an Agent call with Sonnet added. Each guard fails open on its own bug, so
one broken guard never disables the others and never blocks a command.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import archived_guard  # noqa: E402
import commit_guard  # noqa: E402
import gh_guard  # noqa: E402
import memory_guard  # noqa: E402
import model_guard  # noqa: E402
import placement_guard  # noqa: E402
import policy_guard  # noqa: E402
import reset_guard  # noqa: E402
from session_check import failed_open  # noqa: E402
import watch_guard  # noqa: E402
from lib import brief, failure_log, local_config, main_checkout, placement_gate, policy, saved_state, usage_sessions  # noqa: E402

# shortcut: a helper that writes nothing for this long counts as gone, since a killed one leaves no end in the transcript; raise it if a live helper is ever
# silent for longer.
HELPER_QUIET = 1800
SEE_HELPERS = "See docs/GATES.md, Helper limit."


WRAPPERS = {"uv", "run", "python", "python3", "-m", "poetry", "bundle", "exec", "npx", "coverage"}
SUITES = [("npm", "test"), ("npm", "run", "test"), ("npm", "t"), ("yarn", "test"), ("pnpm", "test"), ("pytest",), ("py.test",),
          ("go", "test"), ("cargo", "test"), ("mvn", "test"), ("mvn", "verify"), ("mvnw", "test"), ("gradle", "test"), ("gradlew", "test"),
          ("dotnet", "test"), ("rspec",), ("phpunit",), ("swift", "test")]
WHOLE_TREE = {".", "./...", "...", "tests", "test", "--"}
NARROWED = re.compile(r"test=|--tests|--filter|--grep|--testNamePattern")


def runs_whole_suite(words: list[str]) -> bool:
    """Whether the words are a test tool's run with no file, name or filter to narrow it."""
    for start in range(len(words)):
        if not set(words[:start]) <= WRAPPERS:
            break
        for suite in SUITES:
            if tuple(words[start:start + len(suite)]) == suite:
                rest = words[start + len(suite):]
                # shortcut: a flag's value (pytest -n 4) reads as a target, so that run passes; tighten if a builder uses it to run everything
                return not any(NARROWED.search(w) or (not w.startswith("-") and w not in WHOLE_TREE) for w in rest)
    return False


def suite_reason(command: str) -> str:
    """Why a headless builder may not run the full suite, which the landing runs once."""
    if not failure_log.headless():
        return ""
    if not any(suite_run(command)):
        return ""
    return f"A build runs only the tests that cover its change. {brief.test_advice(Path.cwd())}"


def suite_run(command: str) -> tuple[bool, bool]:
    """(whether a command line runs the whole suite, whether it runs more test files than a build may): the whole suite is the
    repo's validate.sh, a unittest discover, or a test tool with nothing to narrow it. Read by suite_reason and the story filing check."""
    suite = many = False
    for _, _, name, args in policy.commands_with_env(command):
        base = [os.path.basename(w.rstrip("/")) for w in args]
        suite |= (os.path.basename(name) == "validate.sh" or (name in policy.SHELLS and [b for b in base if not b.startswith("-")][:1] == ["validate.sh"])
                  or ("unittest" in args and "discover" in args) or runs_whole_suite([os.path.basename(name)] + base))
        many |= "smoke_runner.py" in base and sum(bool(re.fullmatch(r"test_\w+\.py", w)) for w in base) > brief.SMOKE_MAX
    return suite, many


def _safely(check, *args):
    try:
        return check(*args)
    except Exception as exc:  # noqa: BLE001 -- fail open, one guard's bug never blocks a command or hides another guard
        try:
            failure_log.record("hook-crash", f"{getattr(check, '__module__', '')}.{getattr(check, '__name__', '')}: {exc!r}", Path.cwd().name)  # bug intake reads it (#1371)
        except Exception:  # noqa: BLE001 -- the record is best effort too
            pass
        return None


def _found(found: list, gate: str, kind: str, why: str, cwd: Path) -> None:
    """Keep a guard's verdict and log it as that guard's trigger."""
    found.append((kind, why))
    _safely(failure_log.record, gate, why, cwd.name)


def _helpers_running(transcript: Path, allowed: dict) -> list[str]:
    """The name of each helper of this chat still running: a background agent its transcripts show no end for, or a start in ALLOWED with no result yet.
    Drops from ALLOWED each start that has a result or has gone quiet."""
    own = {p: p.stat().st_mtime for p in usage_sessions.subagents(transcript)}
    agents: dict = {}
    launched: dict = {}
    for path in [*own, transcript]:  # a helper's own starts are in its file, and the chat's file comes last so an end it records counts
        if not path.is_file():
            continue
        for row in usage_sessions.rows(path):
            try:
                usage_sessions.agent_events(row, agents, launched)
                if row.get("type") == "user":
                    for block in usage_sessions.blocks(row):
                        allowed.pop(block.get("tool_use_id"), None)
            except (AttributeError, KeyError, TypeError):  # a row of another shape
                continue
    now = time.time()
    wrote = {p.stem.removeprefix("agent-"): at for p, at in own.items()}
    for call in [c for c, start in allowed.items() if now - max(start["at"], *wrote.values(), 0) >= HELPER_QUIET]:
        del allowed[call]
    return [f'"{name}" (agent {ident})' for ident, (name, at) in agents.items() if now - max(wrote.get(ident, 0), at) < HELPER_QUIET] \
        + [f'"{start["name"]}"' for start in allowed.values()]


def helper_reason(data: dict) -> str:
    """The refusal for a chat's helper start, or an empty string. An allowed start is kept in helpers.json in the OliverCode home until the transcript
    holds its result, because the transcript lags behind starts made together. A runner's headless session is no chat."""
    if data.get("tool_name") not in model_guard.AGENT_TOOLS or failure_log.headless():
        return ""
    tool_input = data.get("tool_input") or {}
    if str(tool_input.get("subagent_type") or "").lower() == "fork":
        return ("A forked helper copies this thread. A reviewer gets a brief and never the history, so start a fresh helper with its own prompt. "
                + SEE_HELPERS)
    load, cores = os.getloadavg()[0], os.cpu_count() or 1
    if load > cores:
        return (f"The one minute load is {load:.2f} on {cores} cores, so no helper starts now. Do the work in this thread, or start it once the load "
                f"is down. {SEE_HELPERS}")
    session, transcript, call = (str(data.get(k) or "") for k in ("session_id", "transcript_path", "tool_use_id"))
    if not (session and transcript and call):
        return ""
    state = saved_state.path("helpers.json")
    with failure_log.locked(state):  # starts made together are judged one at a time
        saved = saved_state.read(state)
        now = time.time()
        chats = {chat: kept for chat, starts in saved.items() if isinstance(starts, dict)  # "v" is the version, not a chat
                 and (kept := {c: s for c, s in starts.items() if now - s["at"] < 86400})}
        mine = chats.setdefault(session, {})
        mine.pop(call, None)
        running = _helpers_running(Path(transcript), mine)
        limit = local_config.max_helpers()
        if len(running) < limit:
            mine[call] = {"at": now, "name": str(tool_input.get("description") or "unnamed")}
        saved_state.write(state, chats)
    if len(running) < limit:
        return ""
    return (f"This chat's limit is {limit} helper{'' if limit == 1 else 's'} at once (maxHelpers in olivercode.local.json), and still running: "
            f"{', '.join(running)}. Wait for a report or stop one before you start another. {SEE_HELPERS}")


def _deny(found: list, gate: str, cwd: Path, check, *args) -> None:
    """Run one guard and keep its reason as a deny."""
    why = _safely(check, *args)
    if why:
        _found(found, gate, "deny", why, cwd)


def verdicts(data: dict) -> list[tuple[str, str]]:
    """(decision, reason) from every guard that has an opinion, in the order the guards run."""
    command = (data.get("tool_input") or {}).get("command") or ""
    cwd = Path(data.get("cwd") or ".")
    found: list[tuple[str, str]] = []
    if command:
        # No raw-text prefilter here: each guard below parses the shell line itself, so a verb
        # split by quoting still reaches it.
        _deny(found, "commit_guard", cwd, commit_guard.reason, command, cwd)
        if not any(k == "deny" for k, _ in found):
            _deny(found, "archived_guard", cwd, archived_guard.reason, command, cwd)
        transcript = str(data.get("transcript_path") or "")  # a scratch-named file the owner's latest message names is a deliverable
        _deny(found, "placement_guard", cwd, placement_guard.reason, command, cwd,
              lambda: ((model_guard.owner_messages(transcript) if Path(transcript).is_file() else []) or [""])[-1])
        _deny(found, "reset_guard", cwd, reset_guard.reason, command, cwd)
        _deny(found, "suite_guard", cwd, suite_reason, command)
    else:
        _deny(found, "placement_guard", cwd, placement_gate.write_violation, data.get("tool_input") or {}, cwd)
    _deny(found, "main_checkout_guard", cwd, main_checkout.reason, data)
    _deny(found, "model_guard", cwd, model_guard.reason, data)
    _deny(found, "watch_guard", cwd, watch_guard.reason, data)
    decided = _safely(policy_guard.decide, data)
    if decided and decided[0]:
        decision, repo = decided
        _safely(policy.log_block, decision, repo, command or (data.get("tool_input") or {}).get("file_path") or "")
        found.append((decision.kind, decision.reason))
    # A GitHub write is counted against the budget, so it is only asked once nothing else has refused the call.
    if command and not any(kind == "deny" for kind, _ in found):
        why = _safely(gh_guard.check, data)
        if why:
            # A commit chained to a gh step still runs: only the gh step is held, so the verdict is an ask with the rewritten command.
            mixed = _safely(gh_guard.hold_only_gh, command, why)
            if mixed:
                data["_gh_hold"] = (why, mixed)
            _found(found, "gh_guard", "ask" if mixed else "deny", why, cwd)
    # A memory write that states a rule is refused; it comes last so another guard's reason is not hidden by it.
    _deny(found, "memory_guard", cwd, memory_guard.reason, data)
    # An allowed helper start counts as running, so it is only asked once nothing else has refused the call.
    if not any(kind == "deny" for kind, _ in found):
        _deny(found, "helper_guard", cwd, helper_reason, data)
    return found


def main() -> int:
    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict):
            return 0
    except json.JSONDecodeError:
        return 0
    if data.get("tool_name") == "Skill":
        saved_state.mark_used(f"skill:{(data.get('tool_input') or {}).get('skill')}")
    found = verdicts(data)
    if found:
        kind, reason = next((v for v in found if v[0] == "deny"), found[0])
        held = data.get("_gh_hold")
        if held and kind == "ask":
            # Another guard's ask must not drop the hold, so the rewritten command runs whichever ask comes first, and every ask's reason is shown.
            reason = " ".join(r for k, r in found if k == "ask")
        out = {"hookEventName": "PreToolUse", "permissionDecision": kind, "permissionDecisionReason": reason}
        if held and kind == "ask":
            out["updatedInput"] = {**data["tool_input"], "command": held[1]}
        print(json.dumps({"hookSpecificOutput": out}))
        return 0
    # Only a call no guard denied or held is allowed with its input changed.
    updated = _safely(model_guard.default_input, data)
    if updated:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow", "updatedInput": updated}}))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001 -- fail open with a stderr note (docs/RULES.md)
        failed_open("pretool_guard", exc)
        raise SystemExit(0)
