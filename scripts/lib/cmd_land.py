"""Launcher command `land`: `olivercode land WORKTREE STORY` puts a story's commit on origin/main, squashed to one commit, rebased, validated up to twice and pushed with retries when main moves.
The log is ~/.olivercode/land/land-REPO-N.log and ends with `RESULT pushed SHA` or a refusal such as `RESULT validate-failed`; `promote` moves the owner's staging branch to main and `promote --rollback` gives main the previous release's content again."""

from __future__ import annotations

import contextlib
import fcntl
import functools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from lib import agent_loop, board_api, failure_log, gh_budget, intake, land_gate, land_steps, local_config, maintain, model, open_issues, owner_queue, placement, repo_state, run_lock, run_scope, saved_state, slowdowns, standard, usage_sessions, validated
from lib.status_rows import kept_rows
from lib.validate_gates import PROGRESS  # the lines that also print on the terminal while a land validates (#776)
from lib import gitfiles

TRIES = 4
BUDGET = 600  # seconds a land keeps retrying after TRIES clean rebases while main keeps moving (#784)
PAUSE = 5
ROLLBACK = "Roll main back to"  # how a rollback commit's subject starts
USAGE = "Usage: olivercode land WORKTREE STORY [--session SESSION_ID]"
# A section is headed by a Markdown heading or a bold line, so a scenario that only says "after landing" is none. The heading stays out of it, and it
# ends at the next heading, bold heading line or story metadata line (#1796).
STEP_HEAD = r"(?:After landing|Machine step)\b"
AFTER_LANDING = re.compile(
    rf"^[ \t]*(?:#{{1,6}}[ \t]*\**{STEP_HEAD}[^\n]*|\*\*{STEP_HEAD}[^\n]*?(?:\*\*|$))(.*?)"
    rf"(?=^[ \t]*(?:#{{1,6}}[ \t]|\*\*{STEP_HEAD}|\*\*[^*\n]+\*\*[ \t:\r]*$)"
    r"|^[ \t*]*(?:Epic|Blocked by|Priority|Size|Work type|Existing coverage checked|Fit|Repeatable|Left out|Files area|Removes tests|Removes assertions|Renames|Creates|Related):"
    r"|\Z)", re.I | re.M | re.S)


NETWORK_VERBS = {"fetch", "push", "pull", "ls-remote"}  # need the owner's own sign-in, so they run unsealed from the main checkout, never the worktree


def _run(wt: Path, log, *cmd: str, env: dict | None = None) -> bool:
    """Run a bare `git ARGS` (cmd[0] is "git") through gitfiles.run, which seals it on a story worktree, and write its output to log.
    A network call (fetch, push, ls-remote, pull) runs from wt's main checkout instead, unsealed, so it carries the owner's own sign-in and
    a push runs the main checkout's pre-push hook, never a worktree's planted one (#3686)."""
    target = land_steps.main_checkout(wt) or wt if cmd[1:2] and cmd[1] in NETWORK_VERBS else wt
    ran = gitfiles.run(target, *cmd[1:], env=env)
    log.write(ran.stdout)
    log.write(ran.stderr)
    return ran.returncode == 0


class _Stop(Exception):
    """Ends a landing from inside its validation with the result word it carries."""


def _untracked(wt: Path) -> set[str]:
    """The `?? path` entries of `git status --porcelain -z` in wt, a directory's kept whole, and a name with a space or a quote as it is."""
    found, fields = set(), iter(gitfiles.run(wt, "status", "--porcelain", "-z").stdout.split("\0"))
    for field in fields:
        if field.startswith("??"):
            found.add(field[3:])
        elif set(field[:2]) & {"R", "C"}:
            next(fields, None)  # a rename's old path is a field of its own
    return found


def _clean_debris(wt: Path, before: set[str]) -> list[str]:
    """Remove every path newly untracked since `before` (a read taken just ahead of the validation command), so a scratch folder a killed
    test left behind is gone before it can dirty a later land's worktree check (#2931). Returns what it removed, sorted."""
    left = sorted(_untracked(wt) - before)
    for path in left:
        target = wt / path.rstrip("/")
        if not target.is_symlink() and target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        else:
            target.unlink(missing_ok=True)
    return left


def _validates(wt: Path, log, after_wait=None) -> bool:
    """Validate up to twice, each run holding a validation turn and sealed from the owner's sign-ins (model.sealed, #3684), in a temp folder of its own
    and held to the runner's time limit; every line goes to the log, and a wait for a turn also prints at that moment.
    A run that waited calls `after_wait` with the seconds, and whatever it leaves newly untracked in wt, pass or fail, is removed before it returns, so it never dirties a later land (#2931)."""
    def waiting(line: str, flush: bool = True) -> None:
        log.write(line + "\n")
        log.flush()
        print(line, flush=flush)

    for _ in range(2):
        agent_loop.WENT_QUIET.discard(str(wt))
        with agent_loop.turn(waiting) as (waited, env, release):
            if waited and after_wait and after_wait(waited):
                return True
            before, edited, fixed = _untracked(wt), agent_loop._changed(wt), False
            began, output, code = time.monotonic(), [], None
            command, env = model.sealed(agent_loop.validation_command(wt) or ["false"], wt, env)
            try:
                with run_scope.popen(command, timeout=agent_loop.VALIDATE_TIMEOUT, env=env, cwd=wt,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", on_quiet=agent_loop.quiet_release(wt, release)) as proc:
                    for line in proc.stdout:
                        log.write(line)
                        output.append(line)
                        if line.startswith(PROGRESS):
                            print(line.rstrip("\n"), flush=True)
                    code = proc.wait()
                if proc.timed_out:
                    log.write(f"validate: ran past {agent_loop.VALIDATE_TIMEOUT} seconds and was stopped.\n")
            except OSError as exc:
                log.write(f"validate: {exc}\n")
            if left := _clean_debris(wt, before):
                log.write(f"validate: removed its own untracked {', '.join(left)}\n")
            if rewrote := agent_loop.restore_rewritten(wt, edited):
                log.write(f"validate: restored its own rewrite of {', '.join(rewrote)}, kept as a patch\n")
            if code is not None:  # a command that never started has no exit code, so it gets no row
                text = "".join(output)
                tail = agent_loop.gate_tail(text)
                if proc.timed_out:
                    code, tail = agent_loop.TIMED_OUT, agent_loop.stopped_tail(text)
                agent_loop.log_validation(wt, waited, time.monotonic() - began, code, tail, text, "landing")
                if code == 0:
                    validated.record(wt, gitfiles.out(wt, "rev-parse", "HEAD^{tree}").strip())
                    return True
                # a fixed check failed and the tests passed, so a second run gives the same result
                fixed = not proc.timed_out and f"{PROGRESS}'smoke' passed" in text and re.search(rf"^{re.escape(PROGRESS)}'[^']+' failed \(exit", text, re.M) is not None
        if str(wt) in agent_loop.WENT_QUIET and code == agent_loop.TIMED_OUT:  # a rerun would hang the same way
            log.write("--- validate went quiet and ran out of time, not rerun\n")
            log.flush()
            return False
        if fixed:
            log.write("--- validate failed on a fixed check with smoke passed, not rerun\n")
            log.flush()
            return False
        log.write("--- validate failed, rerun\n")
        log.flush()
    return False


def refusal(wt: Path) -> tuple[str, str]:
    """(result word, message) when wt must not land: it holds uncommitted files, which the push would leave behind, or it has no validation command,
    which no run can pass. ("", "") when it may land."""
    dirty = [line[3:] for line in gitfiles.run(wt, "status", "--porcelain").stdout.splitlines() if line.strip()]
    if dirty:
        return "dirty-worktree", f"Refused: {wt} {standard.DIRTY}, so nothing landed: {', '.join(dirty[:10])}. Commit them by explicit path or remove them."
    if agent_loop.validation_command(wt) is None:
        return "no-validate", f"Refused: {wt} {standard.NO_VALIDATE}, so nothing can check the commit and it is not read as done. Fix: {agent_loop.NO_VALIDATION_FIX}"
    return "", ""


def story_title(wt: Path, story: str) -> str:
    """The story's title, or "" when it cannot be read."""
    slug = land_steps.story_slug(wt)
    return (board_api.gh_text(f"repos/{slug}/issues/{story}", "--jq", ".title") or "").strip() if slug else ""


def _story_comment(wt: Path, story: str, text: str, told: set[str], log) -> None:
    """Post text on the story unless this land already did, as `told` records, so a retry repeats no comment; a failed post changes nothing about the landing, whose log already says it.
    Where OliverCode may write nothing (log_action.write_refusal), the log and the terminal say why once and the landing goes on."""
    if text not in told and (slug := land_steps.story_slug(wt)):
        told.add(text)
        from log_action import write_refusal  # noqa: PLC0415 -- backlog_setup puts the backlog scripts on the path
        if why := write_refusal(slug, land_steps.main_checkout(wt) or wt, board_api.gh_api):
            line = f"No comment is posted on story #{story}: {why}."
            if line not in told:
                told.add(line)
                log.write(line + "\n")
                print(line, flush=True)
            return
        board_api.gh_text(f"repos/{slug}/issues/{story}/comments", "-f", f"body={text}")


def pending_step(wt: Path, story: str, body: str, log) -> None:
    """For a body with an after-landing section, queue one open owner line, a release decision, naming the story and the step, and say it in the log and on the terminal.
    A section whose text starts with "Nothing" has no step. Its key is its own, so it never holds back the story's stop line. The push is done, so a queue that cannot be written fails nothing."""
    found = [text for text in AFTER_LANDING.findall(body) if not re.match(r"[\W_]*Nothing\b", text, re.I)]
    if not found:
        return
    step = " ".join(" ".join(found).split()).strip(" :*")[:300] or "read it in the story"
    key = f"after-landing:{land_steps.story_slug(wt)}#{story}"
    line = f"{land_steps.PENDING} for story #{story}: {step}"
    try:
        try:
            owner_queue.add("land", line, key=key, decision="release")
        except ValueError:  # the queue refuses text that reads as a secret, so the line points at the story instead
            line = f"{land_steps.PENDING} for story #{story}: read it in the story"
            owner_queue.add("land", line, key=key, decision="release")
    except OSError as exc:
        line += f" (no owner line was written: {exc})"
    log.write(line + "\n")
    print(line, flush=True)


PROBE_FENCE = ("import json, sys; sys.path.insert(0, 'scripts'); from lib import model; "
               "print(json.dumps(model.build_fence(sys.argv[1], sys.argv[2], model.builder_env())))")


SIGNED_OUT = re.compile(r"not logged in|please run /login|invalid api key|authentication_error|oauth token|\b401\b", re.I)


def _probe_session(wt: Path, base: str) -> str:
    """"" when the branch leaves scripts/lib/model.py alone or the fence it builds starts one real session, else why not.
    The branch's code only prints its fence in a sealed run; installed code keeps the sandbox and permissions keys, builds the arguments, and starts claude with no tools."""
    if not agent_loop.is_engine_repo(wt) or not gitfiles.out(wt, "diff", "--name-only", f"origin/{base}...HEAD", "--", "scripts/lib/model.py").strip():
        return ""
    if not shutil.which("claude"):
        return "The probe could not run: claude is not on PATH."
    with tempfile.TemporaryDirectory() as folder:
        folder = os.path.realpath(folder)
        command, env = model.sealed([sys.executable, "-c", PROBE_FENCE, folder, folder], wt)
        try:
            read = subprocess.run(command, capture_output=True, text=True, timeout=120, cwd=wt, env=env)
            theirs = json.loads(read.stdout)
            fence = {key: theirs[key] for key in ("sandbox", "permissions")}
        except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as err:
            return f"The branch's session settings could not be read: {err}"
        argv = ["claude", "-p", "--output-format", "json", "--max-turns", "1", "--strict-mcp-config", "--mcp-config", model.EMPTY_MCP,
                "--setting-sources", "project,local", "--settings", json.dumps(fence), "--tools", ""]
        try:
            ran = subprocess.run(argv, input="Reply with ok.", capture_output=True, text=True, timeout=300, cwd=folder, env=model.builder_env())
        except (OSError, subprocess.TimeoutExpired) as err:
            return f"The probe could not run: {err}"
    try:
        failed = bool(json.loads(ran.stdout).get("is_error"))
    except (ValueError, AttributeError):
        failed = True
    said = (ran.stderr + ran.stdout).strip()[-800:]
    if (ran.returncode or failed) and SIGNED_OUT.search(said):
        return f"The probe could not run: claude is signed out. {said}"
    return f"Claude Code refused the session settings: {said}" if ran.returncode or failed else ""


def land(wt: Path, story: str, log, body: str | None, title: str = "") -> tuple[str, str]:
    """Run the landing recipe in wt, writing to log. Returns (result word, short sha).
    body is the story's body, None when it could not be read."""
    for kept in gitfiles.run(wt, "branch", "--list", f"stash/story-{story}-*",
                             "--format=%(refname:short)").stdout.split():
        log.write(f"Uncommitted work that did not reapply is saved on branch {kept}.\n")
    word, why = refusal(wt)
    if word:
        log.write(why + "\n")
        return word, ""
    main = land_steps.main_checkout(wt)
    if main and main != wt and land_steps.link_venv(main, wt):
        log.write(f"linked the dependency folders of {main} into {wt}\n")
    base = gitfiles.default_branch(wt)
    if body is None:
        log.write(f"Refused: story #{story} could not be read over REST, so its Files area is "
                  "unknown and nothing landed.\n")
        return "scope-unchecked", ""
    if text := land_steps.grew(wt, base, title, body):
        log.write(text + "\n")
        return "grew", ""
    if text := _probe_session(wt, base):
        log.write(text + "\n")
        return "validate-failed", ""
    # the branch's own commits, put back when nothing is pushed
    head = gitfiles.run(wt, "rev-parse", "HEAD").stdout.strip()
    rebased = functools.partial(_rebased, wt, story, body, head, base, set(), log)
    deadline, attempt = time.monotonic() + BUDGET, 0
    word = "main-kept-moving"

    def waited(seconds: float) -> bool:
        """After a wait for a turn, validate what the base holds now, and leave the wait out of
        the retry budget."""
        nonlocal deadline
        deadline += seconds
        _run(wt, log, "git", "fetch", "-q", "origin")
        moved = not _run(wt, log, "git", "merge-base", "--is-ancestor", f"origin/{base}", "HEAD")
        return moved and rebased()

    while attempt < TRIES or time.monotonic() < deadline:
        if attempt >= TRIES:
            log.write("--- main moved again, waiting to retry\n")
            log.flush()
            time.sleep(PAUSE)
        attempt += 1
        _run(wt, log, "git", "fetch", "-q", "origin")
        try:
            if not rebased() and not _validates(wt, log, after_wait=waited):
                word = "validate-failed"
                break
        except _Stop as stop:
            word = stop.args[0]
            break
        _run(wt, log, "git", "fetch", "-q", "origin")
        if not _run(wt, log, "git", "merge-base", "--is-ancestor", f"origin/{base}", "HEAD"):
            continue
        # land pushes only its own landing branch, which may be the owner's engineBranch. The push runs from the main checkout (_run routes a
        # network verb there), so it names wt's HEAD by its sha: "HEAD" there would mean the main checkout's own HEAD, not wt's (#3686).
        tip = gitfiles.out(wt, "rev-parse", "HEAD").strip()
        env = {**os.environ, "ALLOW_BRANCH_PUSH": "1"}
        if tip and _run(wt, log, "git", "push", "origin", f"{tip}:{base}", env=env):
            sha = gitfiles.run(wt, "rev-parse", "--short", "HEAD").stdout.strip()
            pending_step(wt, story, body, log)
            return "pushed", sha
        _run(wt, log, "git", "fetch", "-q", "origin")
        if _run(wt, log, "git", "merge-base", "--is-ancestor", f"origin/{base}", "HEAD"):
            word = "push-failed"  # main did not move, so the push error in the log is the reason
            break
    # the branch's own commits, so a later land does not amend them a second time
    _run(wt, log, "git", "reset", "-q", "--keep", head)
    return word, ""


def _rebased(wt: Path, story: str, body: str, head: str, base: str, told: set[str], log) -> bool:
    """Squash and rebase on the fetched base and check the commit; raises _Stop on a refusal, and True when its tree needs no validation (a pass is on record, or nothing the base gained changes a file of the story, a test that imports one or a module such a test imports).
    shortcut: imports are followed one level, by module name, upgrade when a break lands that a test reaches through a second module or a path it reads."""
    # the base HEAD passed on, when it did, read before the reset drops that commit
    passed = validated.recorded_pass(gitfiles.out(wt, "rev-parse", "HEAD^{tree}").strip())
    prior = gitfiles.out(wt, "merge-base", "HEAD", f"origin/{base}").strip() if passed else ""
    gitfiles.run(wt, "reset", "-q", "--keep", head)
    if not land_steps.squash(wt, story, log):
        raise _Stop("squash-failed")
    if (rebased := gitfiles.rebase(wt, f"origin/{base}")).returncode:
        log.write(rebased.stdout + rebased.stderr)
        _run(wt, log, "git", "reset", "-q", "--keep", head)
        raise _Stop("rebase-conflict")
    area, since = intake.files_area(body), f"origin/{base}"
    # a file outside the Files area is named and still lands: refusing it made every restart
    # repeat the edit, and the reader judges it
    changed = gitfiles.run(wt, "diff", "--name-only", "--no-renames", "-z", since, "HEAD").stdout
    outside = [p for p in changed.split("\0") if p and area and not intake.in_area(p, area)]
    if outside:
        names = ", ".join(outside)
        log.write(f"Note: this commit changes {names}, outside story #{story}'s Files area "
                  f"({', '.join(area)}).\n")
        _story_comment(wt, story, f"This commit changes files outside the Files area: {names}. "
                       f"The Files area is {', '.join(area)}.", told, log)
    for word, check in (("weakened-test", lambda: land_gate.weakening(wt, since, int(story)) or land_steps.rewrote_expected(wt, since, area)),
                        ("unplanned-file", lambda: area and land_steps.unplanned(wt, since, body))):
        if text := check():
            log.write(text + "\n")
            raise _Stop(word)
    tree = gitfiles.out(wt, "rev-parse", "HEAD^{tree}").strip()
    if passed := validated.recorded_pass(tree):
        log.write(f"--- tree {tree[:12]} passed validation at {passed['time']}, so land reuses "
                  "that record and does not validate again\n")
        return True
    # only a validate.sh repo has its tests mapped to the files they import
    if not prior or agent_loop.validation_command(wt) != ["bash", "scripts/validate.sh"]:
        return False
    def names(a: str, b: str) -> set[str]:  # -z: git quotes an accented name otherwise, and it would never match the module it imports
        return {p for p in gitfiles.out(wt, "diff", "--name-only", "--no-renames", "-z", a, b).split("\0") if p}
    own = names(since, "HEAD")
    gained = names(prior, since)
    if land_steps.other_code(own) and land_steps.other_code(gained):
        return False
    tests = set(land_steps.validate_tests(wt, list(own)))
    texts = "\n".join((wt / t).read_text(encoding="utf-8", errors="replace")
                      for t in tests if (wt / t).is_file())
    modules = {Path(p).stem for p in gained if p.endswith(".py")}
    if gained & (own | tests) or any(land_steps.imports(texts, {m}) for m in modules):
        return False
    validated.record(wt, tree)
    commits = gitfiles.out(wt, "log", "--format=%h %s", f"{prior}..{since}").splitlines()
    log.write(f"--- {since} gained commits unrelated to this story, so the passed result stands "
              f"and land does not validate again: {'; '.join(commits)}\n")
    return True


def cleanup(wt: Path) -> list[str]:
    """Delete a landed story's worktree, local branch and remote branch. Returns one line per thing removed or kept and why.
    Nothing is removed while the worktree has uncommitted changes or a commit that is not on origin/main, and main is never touched."""
    branch = gitfiles.run(wt, "branch", "--show-current").stdout.strip()
    main = land_steps.main_checkout(wt)
    if main is None or gitfiles.run(wt, "merge-base", "--is-ancestor", "HEAD", f"origin/{gitfiles.default_branch(wt)}").returncode != 0:
        return [f"Kept {wt}: it has commits that are not on origin/{gitfiles.default_branch(wt)}."]
    if gitfiles.run(wt, "status", "--porcelain").stdout.strip():
        return [f"Kept {wt}: it has uncommitted changes."]
    lines = [placement.remove_checkout(wt)]
    if not lines[0].startswith("REMOVE") or not branch:
        return lines
    lines.append(placement.remove_branch(main, branch, "local"))
    if gitfiles.run(main, "ls-remote", "--exit-code", "--heads", "origin", branch).returncode == 0:
        gitfiles.run(main, "fetch", "--quiet", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}")  # the lease and the held check read the sha origin has now
        lines.append(placement.remove_branch(main, branch, "origin"))
    return lines


def _repo_name(wt: Path) -> str:
    main = land_steps.main_checkout(wt)
    return (main or wt).name


@contextlib.contextmanager
def _claim(lock: Path):
    """Hold the story's lock while the block runs; yields "" once it is held here, else the pid of the land that holds it.
    The kernel drops a flock when its holder exits, so no lock goes stale, and a land never removes the file, since two lands could then each lock their own copy."""
    with open(lock, "a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.seek(0)
            yield handle.read().strip() or "unknown"
            return
        handle.truncate(0)
        handle.write(str(os.getpid()))
        handle.flush()
        yield ""


def log_chat_build(wt: Path, story: str, session: str, size: str, began: float) -> None:
    """Write a chat build's run-log rows: claimed, the lead thread's tokens, one row per subagent transcript, and landed, counted from BEGAN (the branch's first reflog entry) to now less the session's earlier landings.
    The rows carry no cost_usd, since a transcript holds no price, and a `round` so status counts their tokens."""
    key, repo = f"story-{story}", _repo_name(wt)
    agent_loop.STORY_SIZE[key] = size
    slug = repo_state.origin(wt)
    named = {"slug": slug} if slug else {}
    agent_loop.log_stage(key, repo, "claimed", runner="thread", at=failure_log.stamp(began), **named)  # the claim is when the window began, so time to land is not zero
    lead = usage_sessions.transcript(session)
    if lead:
        try:
            with failure_log.locked(failure_log.home() / "chat-tokens"):  # a second landing waits, then reads the rows this one wrote
                # one token row for the lead transcript and each subagent transcript that has messages no earlier row of the session counted. The count starts at the
                # latest earlier landing, and also takes what lies from BEGAN to the first counted moment, as when this branch is older than the one that landed first.
                earlier = [r for r in kept_rows() if r.get("session") == session and "from" in r]  # a headless round names its session and covers no span (#1660)
                counted = (min(r["from"] for r in earlier), max(r["until"] for r in earlier)) if earlier else None
                start, end, seen = min(began, counted[1]) if counted else began, time.time(), set()
                for runner, path in [("thread", lead), *(("subagent", p) for p in usage_sessions.subagents(lead))]:  # a workflow's agents sit a folder deeper
                    tokens = usage_sessions.usage_between(path, start, end, counted, seen)
                    if tokens["model"]:
                        agent_loop.append_run_log({"story": key, "repo": repo, "size": size, **named, "runner": runner, "session": session, "round": 1,
                                                   "at": failure_log.stamp(end), "from": start, "until": end, **tokens})
        except (OSError, ValueError) as err:
            print(f"No token row was written for story #{story}, because the run log could not be read or locked ({err}).")
    agent_loop.log_stage(key, repo, "landed", started_at=began, runner="thread", **named)


def _began(wt: Path) -> float:
    """When the worktree's branch got its first reflog entry, as epoch seconds; now when it has none."""
    entries = gitfiles.run(wt, "reflog", "show", "--date=unix", "--format=%gd", "HEAD").stdout.split()  # HEAD@{seconds}: the entry's own time, not its commit's
    return float(entries[-1].partition("{")[2].rstrip("}")) if entries else time.time()


def _main_once(command):
    """Run command with each path's main checkout asked of git once: this module, land_steps and land_gate otherwise ask about a dozen times a landing.
    A landing runs alone in its own process (drain_io starts `olivercode land`), so the swapped functions are put back before any other caller reads them."""
    @functools.wraps(command)
    def wrapped(*args):
        saved = {module: module.main_checkout for module in (land_steps, repo_state)}
        swap = lambda asks: [setattr(module, "main_checkout", ask) for module, ask in asks.items()]  # noqa: E731
        swap({module: functools.cache(lambda path, own=False, ask=ask: ask(path, own=own)) for module, ask in saved.items()})
        try:
            return command(*args)
        finally:
            swap(saved)
    return wrapped


@_main_once
def command_land(argv: list[str]) -> int:
    session = ""
    if len(argv) == 4 and argv[2] == "--session":
        session, argv = argv[3], argv[:2]
    if len(argv) != 2 or argv[0].startswith("-") or not argv[1].lstrip("#").isdigit() or not (Path(argv[0]) / ".git").exists():
        print(USAGE)
        return 2
    wt, story = Path(argv[0]).resolve(), argv[1].lstrip("#")
    began = _began(wt)
    key = f"{_repo_name(wt)}-{story}"
    path = saved_state.path(f"land/land-{key}.log")
    path.parent.mkdir(parents=True, exist_ok=True)
    with _claim(saved_state.path(f"land/land-{key}.lock")) as running:
        if running:
            print(f"A land for story #{story} is already running (pid {running}). Its log: {path}")
            return 1
        with path.open("w") as log:
            body = land_steps.story_body(wt, story)
            result, sha = land(wt, story, log, body, story_title(wt, story))
            line = f"RESULT {result} {sha}".strip()
            log.write(line + "\n")
    print(f"{line} (log: {path})")
    if session and result == "pushed":
        log_chat_build(wt, story, session, intake.size_of({"body": body or ""}), began)
    if result in ("dirty-worktree", "no-validate"):
        print(refusal(wt)[1])
    if result != "pushed":
        print(f"No branch was pushed. The work stays in {wt}.")
        return 1
    slug = land_steps.story_slug(wt)
    failed = _failed_checks(slug, sha) if slug and sha else []
    root, branch = land_steps.main_checkout(wt), gitfiles.default_branch(wt)  # read before cleanup removes the worktree
    for line in cleanup(wt):
        print(line)
    if failed:
        print(f"Deploy check failed: {slug} {sha[:8]} check {', '.join(failed)}. Story #{story} stays open, and the fix is not live.")
    if root is None:
        print("Main checkout not found, so its fast-forward is skipped.")
        return 1 if failed else 0
    behind, state, moved = maintain.fast_forward(root, fetch=True, branch=branch)  # the story's own repo, never OliverCode's checkout (#1012)
    if moved:
        print(f"Main checkout fast-forwarded {behind} commit(s).")
    elif behind:
        print(f"Main checkout left alone: {behind} commit(s) behind origin/{branch} and {state}.")
    return 1 if failed else 0


def _rehearse_upgrade(repo: Path, wt: Path, head: str) -> tuple[bool, str]:
    """(passed, output) of the update a main user runs, rehearsed to head in a sandbox HOME by scripts/qa/rehearse-upgrade.sh, sealed from the
    owner's sign-ins (model.sealed, #3684)."""
    command, env = model.sealed(["bash", str(wt / "scripts" / "qa" / "rehearse-upgrade.sh"), str(repo), head], wt)
    try:
        ran = subprocess.run(command, capture_output=True, text=True, timeout=900, env=env)
    except (OSError, subprocess.TimeoutExpired) as err:
        return False, f"the rehearsal could not run: {err}"
    return ran.returncode == 0, (ran.stdout + ran.stderr).strip()


def _check_runs(slug: str, sha: str) -> list[dict] | None:
    """The check runs of a commit over REST, or None when they could not be read."""
    try:
        out = board_api.gh_text(f"repos/{slug}/commits/{sha}/check-runs?per_page=100", "--paginate", "--jq", ".check_runs[] | tojson")
        return None if out is None else [json.loads(line) for line in out.splitlines()]
    except ValueError:
        return None


def _failed_checks(slug: str, sha: str) -> list[str]:
    """The names of the checks that finished badly on a landed commit. A check still running or unread is not a failure here."""
    return [str(r.get("name")) for r in _check_runs(slug, sha) or [] if r.get("conclusion") in ("failure", "timed_out", "cancelled", "action_required")]


def _ci_refusal(slug: str, sha: str) -> str:
    """The check and its state when CI has not passed on sha, else ""."""
    runs = _check_runs(slug, sha)
    if runs is None:
        return f"Refused: CI on {sha[:8]} could not be read, so nothing was promoted."
    for r in runs:
        if r.get("status") != "completed" or r.get("conclusion") not in ("success", "neutral", "skipped"):
            return f"Refused: CI check {r.get('name')} is {r.get('conclusion') or r.get('status')} on {sha[:8]}, so nothing was promoted."
    return "" if runs else f"Refused: CI has no check on {sha[:8]}, so nothing was promoted."


def _p0_refusal(issues: list | None) -> str:
    """The refusal naming every open P0 story, or when the open stories could not be read (None), else ""."""
    if issues is None:
        return "Refused: the open stories could not be read, so nothing was promoted."
    p0 = [f"#{i['number']}" for i in issues if open_issues.priority(i) == "P0"]
    return f"Refused: P0 stories are open ({', '.join(p0)}), so nothing was promoted." if p0 else ""


def _release_refusal(repo: Path) -> str:
    """Why this checkout cannot move main, else "" with origin fetched."""
    if not local_config.is_maintainer() or not agent_loop.is_engine_repo(repo):
        return "Refused: promote moves the owner's engineBranch to main, and this machine's settings name none for this repo."
    if gitfiles.sealed_repo(repo):  # a sealed folder hides the owner's sign-in from git, so the first push would fail after the rehearsal
        home = land_steps.main_checkout(repo, own=True) or "the main checkout"
        return f"Refused: {repo} is a linked worktree, which cannot push with the maintainer's sign-in, so nothing was done. Run it from the main checkout: {home}."
    if gitfiles.run(repo, "fetch", "-q", "origin").returncode:
        return "Refused: git fetch origin failed, so staging and main are unknown."
    return ""


@contextlib.contextmanager
def _detached(repo: Path, commit: str):
    """A temporary worktree of repo at commit, with its dependency folders, removed on exit. None when git cannot make one."""
    with tempfile.TemporaryDirectory(prefix="olivercode-promote-") as tmp:
        scratch = Path(tmp).resolve()  # as land_steps does for a batch: a check started through a linked folder can run nothing
        with gitfiles.temp_worktree(repo, commit, scratch) as made:
            if made:
                land_steps.link_venv(repo, scratch)
            yield scratch if made else None


def _push(repo: Path, refspec: str) -> subprocess.CompletedProcess:
    """Push refspec from the main checkout REPO to origin, unsealed, which the push hook allows for a release. refspec names its commit or tag
    by sha, never HEAD, since repo's own HEAD (not the scratch worktree's) is what a bare "HEAD" would mean here (#3686)."""
    return gitfiles.run(repo, "push", "origin", refspec, env={**os.environ, "ALLOW_BRANCH_PUSH": "1"})


def _why(pushed: subprocess.CompletedProcess) -> str:
    """Git's own words for a refused push."""
    return (pushed.stdout + pushed.stderr).strip()


def promote(repo: Path) -> int:
    """Put one commit of staging's files on main's head after CI, the upgrade rehearsal and one validation, tag the released staging head, merge main into staging with the ours strategy, and label each story since the last release `on-main`.
    It refuses on an open P0 story, and a refusal before the main push leaves main, staging and every label as they were, while one after it leaves main released and says what to run."""
    staging, slug = local_config.setting("engineBranch") or "", land_steps.story_slug(repo)
    if slug and run_lock.active(slug):
        print("Refused: a drain is running in this repo, which would slow the timing. Stop it or wait until it ends.")
        return 1
    if why := _release_refusal(repo):
        print(why)
        return 1
    main = gitfiles.RELEASE_BRANCH
    if gitfiles.run(repo, "merge-base", "--is-ancestor", f"origin/{main}", f"origin/{staging}").returncode:
        fix = f"Merge {main} into {staging} first."
        if gitfiles.run(repo, "log", "-1", "--format=%s", f"origin/{main}").stdout.startswith(ROLLBACK):
            fix = f"A plain merge would take the rolled back work off {staging}: run `git merge -s ours origin/{main}` on {staging} and push it."
        print(f"Refused: origin/{main} has a commit origin/{staging} lacks, so nothing was pushed. {fix}")
        return 1
    last = gitfiles.run(repo, "describe", "--tags", "--abbrev=0", "--match", "released/*", f"origin/{staging}")  # the staging head of the last release
    since = last.stdout.strip() if not last.returncode else f"origin/{main}"
    ahead = gitfiles.run(repo, "log", "--reverse", "--no-merges", "--format=%s", f"{since}..origin/{staging}").stdout.splitlines()
    if not ahead:
        print(f"origin/{staging} holds nothing that origin/{main} lacks, so nothing was promoted.")
        return 0
    edited = gitfiles.run(repo, "log", "-1", "--format=%H", f"origin/{staging}", "--", "CHANGELOG.md").stdout.strip()
    if edited and (late := gitfiles.run(repo, "log", "--no-merges", "--format=%s", f"{edited}..origin/{staging}").stdout.splitlines()):
        print(f"Refused: {len(late)} changes landed since CHANGELOG.md was last edited, so nothing was promoted. Update it, then run promote again:\n" + "\n".join(late))
        return 1
    head = gitfiles.run(repo, "rev-parse", f"origin/{staging}").stdout.strip()
    issues = open_issues.fetch(slug) if slug else None  # the P0 check reads it
    why = _p0_refusal(issues) or _ci_refusal(slug, head)
    if why:
        print(why)
        return 1
    stories = list(dict.fromkeys(m.group(1) for s in ahead if (m := re.search(r"\(#(\d+)\)\s*$", s))))
    with _detached(repo, head) as wt:
        if wt is None:
            print("Refused: a worktree for the promotion could not be made.")
            return 1
        rehearsed, said = _rehearse_upgrade(repo, wt, head)
        if not rehearsed:
            print(f"Refused: a main user's update to {staging} fails in a sandbox, so nothing was promoted.\n{said}")
            return 1
        began: list[float] = []  # filled once the run holds its turn, so a wait is not timed (#1714)
        with agent_loop.holding("landing", fresh=True):
            passed, tail = agent_loop.validate(wt, lambda: began.append(time.monotonic()))
        if not passed:
            print(f"Refused: the repo's validation failed on {staging}, so nothing was promoted. Failing gate output:\n{tail}")
            return 1
        took, limit = time.monotonic() - began[0], slowdowns.VALIDATION_BUDGET
        if took > limit:
            print(f"Refused: the validation of {staging} took {math.ceil(took)} seconds, over the {limit}-second limit, so nothing was promoted.")
            return 1
        old = gitfiles.run(repo, "rev-parse", f"origin/{main}").stdout.strip()
        archive = f"archive/{main}-{time.strftime('%Y-%m-%d')}"
        if _push(repo, f"{old}:refs/tags/{archive}").returncode:
            print(f"The tag {archive} could not be pushed, so main's old head is tagged {archive}-{old[:8]}.")
            archive += f"-{old[:8]}"  # the day's tag may be taken by an earlier promote, so this one takes a name of its own
            if (pushed := _push(repo, f"{old}:refs/tags/{archive}")).returncode:
                print(f"Refused: the tag {archive} could not be pushed at main's old head, so main was not moved and nothing was promoted.\n{_why(pushed)}")
                return 1
        names = ", ".join(f"#{n}" for n in stories) or "no numbered story"
        release = gitfiles.run(repo, "commit-tree", f"{head}^{{tree}}", "-p", old, "-m", f"Release {staging} {head[:8]}: {names}").stdout.strip()
        pushed = _push(repo, f"{release}:refs/heads/{main}") if release else None
        if not release or pushed.returncode:
            print(f"Refused: the release commit could not be made, or origin/{main} moved or rejected the push, so nothing was promoted. Run promote again."
                  + (f"\n{_why(pushed)}" if pushed else ""))
            return 1
        print(f"{main} gained one commit, {release[:8]}, with the files of {staging} at {head[:8]}, which carries {names}.")
        fix = f"Run `git merge -s ours origin/{main}` on {staging} and push it before the next promote."
        if (pushed := _push(repo, f"{head}:refs/tags/released/{staging}-{head[:8]}")).returncode:
            print(f"Refused: the tag released/{staging}-{head[:8]} could not be pushed, so the next release cannot tell which stories it carries, and no label changed. Push that tag at {head[:8]}, then {fix[0].lower()}{fix[1:]}\n{_why(pushed)}")
            return 1
        merged = gitfiles.run(wt, "merge", "-s", "ours", "--no-edit", "-m", f"Merge {main} into {staging} after the release", release)
        merged_sha = gitfiles.out(wt, "rev-parse", "HEAD").strip()
        pushed = _push(repo, f"{merged_sha}:refs/heads/{staging}") if not merged.returncode and merged_sha else None
        if not pushed or pushed.returncode:
            print(f"Refused: {main} is released but {staging} could not take it, and no label changed. {fix}" + (f"\n{_why(pushed)}" if pushed else ""))
            return 1
        unlabeled = [n for n in stories if board_api.gh_text(f"repos/{slug}/issues/{n}/labels", "-f", "labels[]=on-main") is None]
        if unlabeled:
            try:
                for n in unlabeled:
                    gh_budget.enqueue(["gh", "api", f"repos/{slug}/issues/{n}/labels", "-f", "labels[]=on-main"], cwd=str(repo))
            except OSError:
                print("These stories lack on-main (GitHub may be rate limited; queue with `olivercode gh-limit queue -- gh ...`): " + ", ".join(f"#{n}" for n in unlabeled))
                return 1
            print(f"{len(unlabeled)} refused on-main label write(s) are queued: send them with `olivercode gh-limit replay`.")
            return 0
        print(f"{len(stories)} stories carry on-main.")
        return 0


def rollback(repo: Path) -> int:
    """Give main the previous release's content in a new commit on its head, after one validation of that content, which the push gate asks for.
    The previous release is the nearest archive/main-* tag behind main, which promote leaves at main's old head."""
    if why := _release_refusal(repo):
        print(why)
        return 1
    main = gitfiles.RELEASE_BRANCH
    if gitfiles.run(repo, "fetch", "-q", "origin", f"+refs/tags/archive/{main}-*:refs/tags/archive/{main}-*").returncode:
        print(f"Refused: the release tags could not be fetched, so {main} was not moved.")
        return 1
    bad = gitfiles.run(repo, "rev-parse", f"origin/{main}").stdout.strip()
    tags = gitfiles.run(repo, "tag", "--merged", bad, "--list", f"archive/{main}-*").stdout.split()
    # a tag at the release branch's own head is a promote that tagged and then could not push
    behind = {tag: count for tag in tags if (count := int(gitfiles.run(repo, "rev-list", "--count", f"{tag}..{bad}").stdout))}
    if not behind:
        print(f"Refused: no archive/{main}-* tag marks a release before origin/{main}, so there is nothing to roll back to.")
        return 1
    tag = min(behind, key=behind.get)
    if not gitfiles.run(repo, "diff", "--quiet", tag, bad).returncode:
        print(f"Refused: origin/{main} already holds the content of {tag}, so nothing was rolled back.")
        return 1
    new = gitfiles.run(repo, "commit-tree", f"{tag}^{{tree}}", "-p", bad, "-m", f"{ROLLBACK} {tag}").stdout.strip()
    with _detached(repo, new) as wt:
        if not new or wt is None:
            print(f"Refused: the rollback commit or its worktree could not be made, so {main} was not moved.")
            return 1
        with agent_loop.holding("landing", fresh=True):
            passed, tail = agent_loop.validate(wt)
        if not passed:
            print(f"Refused: the repo's validation failed on the content of {tag}, so {main} was not moved. Failing gate output:\n{tail}")
            return 1
        pushed = _push(repo, f"{new}:refs/heads/{main}")
        if pushed.returncode:
            print(f"Refused: the push to {main} failed, so nothing was rolled back.\n{_why(pushed)}")
            return 1
    staging = local_config.setting("engineBranch")
    print(f"{main} holds the content of {tag} again, in the new commit {new[:8]} on {bad[:8]}. Before the next promote, run "
          f"`git merge -s ours origin/{main}` on {staging} and push it: a plain merge would take the rolled back work off {staging}.")
    return 0


def command_promote(argv: list[str]) -> int:
    if argv not in ([], ["--rollback"]):
        print("Usage: olivercode promote [--rollback]")
        return 2
    top = gitfiles.run(Path.cwd(), "rev-parse", "--show-toplevel").stdout.strip()
    if not top:
        print("Refused: promote runs inside the OliverCode checkout.")
        return 1
    return (rollback if argv else promote)(Path(top))
