"""Launcher command `handoff`: one live handoff per project, deleted once the next thread has read it (#1321).

`olivercode handoff write PROJECT FILE` files FILE as PROJECT-handoff-DATE.md in the handoff folder and deletes the project's other handoffs, then prints the
desktop-app calls that start the next thread on Sonnet (#1556) under its name, pin it and unpin this one (#1488). It starts nothing itself. When the app would
not start it without a card, the steps keep the work in the writing thread and ask the owner nothing (#1572).
`olivercode handoff read PROJECT` prints the handoff and deletes it, with no archive copy. A thread with no number yet gets the calls that name it
"PROJECT N", N from 1 to 10 (#1353), pin it and set its model to Sonnet. The thread that takes the number `write` reserved makes
them only when its title or pin is missing. Only regular files named PROJECT-handoff-*.md count, so
another project's handoffs and a folder that merely holds the word are left alone. Before write files anything it parses each `olivercode drain`
and `olivercode dispatch` command in FILE, without running one, and refuses a handoff whose command would print a usage error.
When `read` runs in another desktop-app thread, the writing thread is recorded as retired and its archive line names its app session id, for the owner to agree to (#1612).
With closeHandedOffChats on, a step that turns its Remote Control off comes first, and `read` starts the check in session_reap that ends its process (#1613).
`read` prints a watch for each drain repo the handoff names, and a heads down line gets one without --until-exit, since its run restarts its own drains.
Once the check ends the old thread, it saves that thread's replies after the handoff for the next thread to read (#1668).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from lib import cmd_dispatch, cmd_drain, cmd_owner, failure_log, gitfiles, session_reap

USAGE = "Usage: olivercode handoff write PROJECT FILE | olivercode handoff read PROJECT"
COMMAND_RE = re.compile(r"`olivercode\s+(drain|dispatch)\b([^`\n]*)`")  # a backticked command, never a sentence that names one
FENCED_RE = re.compile(r"\s*(?:\$\s*)?olivercode\s+(drain|dispatch)\b(.*)")  # a whole line inside a code fence
THREAD_NUMBERS = "thread-numbers.json"  # project -> last thread number, in the OliverCode home, never in the handoff folder
THREAD_SESSIONS = "thread-sessions.json"  # each session's thread number, each project's pinned session and what `write` reserved for `read`
KEEP_SESSIONS = 20
DETACH_STEP = ('Detach: if this session nests under the session that started it, call detach_session with "self". '
               'Skip the call when this session is already at the top level or the owner placed it.')


def handoff_dir() -> Path:
    return Path(os.environ.get("OLIVERCODE_HANDOFF_DIR") or Path.cwd()).expanduser()


def handoffs(project: str, folder: Path) -> list[Path]:
    """The project's handoff files in `folder`, newest first. A folder or a name for another project is not one."""
    pattern = re.compile(rf"{re.escape(project)}-handoff-.+\.md")
    found = [p for p in folder.glob("*.md") if p.is_file() and pattern.fullmatch(p.name)] if folder.is_dir() else []
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


def session() -> str:
    """This thread's CLAUDE_CODE_SESSION_ID: the key the state files use. The desktop app names a thread by app_session()."""
    return os.environ.get("CLAUDE_CODE_SESSION_ID", "")


def app_session() -> str:
    """This thread's id in the desktop app, '' outside the app. The calls to the app name it, never session()."""
    return os.environ.get("CLAUDE_CODE_HOST_SESSION_ID", "")


def unpin_step(old: str, app: str, when: str = "") -> str:
    """The pin call that takes the pin from the old thread, named by its app id `app` ('' when unknown); `old` is its session() key. An open
    owner-queue item that names either id keeps the pin, and the line it gets names neither."""
    if ({old, app} - {""}) & {i["session"] for i in cmd_owner.open_items()}:
        return "Pin: an open owner-queue item names the old thread, so it stays pinned."
    return f"Pin: {when}call set_pinned for {app} with pinned=false." if app else ""


def name_steps(project: str, number: int, sid: str, old: str, old_app: str) -> list[str]:
    """The calls that give a thread its title, the pin and the Sonnet model, and take the pin from `old`, the session that held it."""
    who = app_session() or "this session"
    steps = [f'Title: call set_session_title for {who} with "{project} {number}", keeping an "{cmd_owner.OWNER_PREFIX}" prefix in front if its current title has one.',
             f"Pin: call set_pinned for {who} with pinned=true.",
             f"Model: call set_session_model for {who} with model sonnet."]
    unpin = unpin_step(old, old_app) if old and old != sid else ""
    return [step for step in (*steps, unpin) if step]


def stored(name: str) -> dict:
    """A state file in the OliverCode home, or {} when it is absent or unreadable."""
    try:
        found = json.loads((failure_log.home() / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def next_thread(project: str) -> int:
    """Take the next thread number for `project`, 1 to 10 and wrapping. Call it inside thread_state, so two threads never take one number."""
    counts = stored(THREAD_NUMBERS)
    last = counts.get(project)
    number = last % 10 + 1 if isinstance(last, int) else 1
    failure_log.write_private(failure_log.home() / THREAD_NUMBERS, json.dumps({**counts, project: number}, indent=2) + "\n")
    return number


def stored_state() -> dict:
    """thread-sessions.json with each key a dict, {} for a key that is absent or not one."""
    found = stored(THREAD_SESSIONS)
    return {key: found[key] if isinstance(found.get(key), dict) else {} for key in ("sessions", "pinned", "reserved", "apps", "retired")}


@contextmanager
def thread_state():
    """thread-sessions.json for one writer at a time, saved on a clean exit with its newest KEEP_SESSIONS entries of each map that keeps a list.
    `apps` maps each session() key to its app id, and `retired` maps a writer's session() key to the app id, the time `read` retired it and
    the time its handoff was last written."""
    path = failure_log.home() / THREAD_SESSIONS
    with failure_log.locked(path):
        state = stored_state()
        yield state
        for key in ("sessions", "apps", "retired"):
            state[key] = dict(list(state[key].items())[-KEEP_SESSIONS:])
        failure_log.write_private(path, json.dumps(state, indent=2) + "\n")


def reserve_thread(project: str, writer: str, writer_app: str) -> tuple[int, str, str]:
    """The number `write` gives the next thread, held until `read` so an overwritten handoff uses no second one, and the project's pinned session
    with its app id. The reservation names the sessions `write` takes the pin from, so `read` can tell one that took it later."""
    with thread_state() as state:
        number = state["reserved"].get(project, {}).get("number") or next_thread(project)
        old = state["pinned"].get(project, "")
        if writer and writer_app:
            state["apps"][writer] = writer_app
        state["reserved"][project] = {"number": number, "unpinned": [writer, old]}
        return number, old, state["apps"].get(old, "")


def pending_writer(project: str) -> tuple[str, str]:
    """The writer of the handoff `read` is about to take, as (session() key, app id), or ('', '') when none is reserved. Read it before
    claim_thread drops the reservation."""
    state = stored_state()
    writer = next(iter(state["reserved"].get(project, {}).get("unpinned", [])), "")
    return writer, state["apps"].get(writer, "")


def reserved_steps(project: str, number: int, sid: str, old: str, old_app: str, unpinned: list[str]) -> list[str]:
    """For the thread that takes `write`'s number. `write`'s calls may never have been made, or its prompt was pasted into a chat by hand, so they are
    given again for a missing title or pin. A session that took the pin after `write` loses it either way."""
    later = bool(old) and old != sid and old not in unpinned
    head = [unpin_step(old, old_app)] if later else []
    return [step for step in (*head, f'Thread: this one is "{project} {number}". If its title says so and it is pinned, no rename or pin step is needed. If either is missing, make these calls:',
                              *name_steps(project, number, sid, "" if later else old, "" if later else old_app)) if step]


def claim_thread(project: str, sid: str, handoff: bool = False) -> tuple[int, list[str]]:
    """Number session `sid` once and record it as the project's pinned one. Returns its number and the title and pin lines for it, [] for a session that
    already holds a number. `handoff` takes the number `write` reserved."""
    with thread_state() as state:
        if sid and app_session():
            state["apps"][sid] = app_session()
        reserved = state["reserved"].pop(project, None) if handoff else None
        held = state["sessions"].get(sid, {}).get(project)
        if held:
            return held, []
        old = state["pinned"].get(project, "")
        old_app = state["apps"].get(old, "")
        number = reserved["number"] if reserved else next_thread(project)
        if sid:
            state["sessions"][sid] = {project: number}
            state["pinned"][project] = sid
    if reserved:
        return number, reserved_steps(project, number, sid, old, old_app, reserved["unpinned"])
    return number, name_steps(project, number, sid, old, old_app)


def commands(text: str):
    """(line number, command name, the text after it, its words) for each `olivercode drain` or `dispatch` command in `text`: a backticked one, or a
    whole line inside a code fence."""
    fenced = False
    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        for name, tail in (FENCED_RE.findall(line) if fenced else COMMAND_RE.findall(line)):
            try:
                words = shlex.split(tail, comments=True)  # a trailing `# note` is not an argument
            except ValueError:
                words = tail.split()
            if words:
                words[-1] = words[-1].rstrip(".,;:)")
            yield number, name, tail.rstrip(), words


def command_errors(text: str) -> list[str]:
    """One 'line N: ...' for each drain or dispatch command in `text` that would print a usage error or name a repo that does not resolve."""
    errors = []
    for number, name, tail, words in commands(text):
        if name == "dispatch":
            if words != ["--plan"] and cmd_dispatch._parse(words) is None:
                errors.append(f"line {number}: `olivercode dispatch{tail}` is a usage error. {cmd_dispatch.USAGE}")
            continue
        if (options := cmd_drain.parse_args(words)) is None:
            errors.append(f"line {number}: `olivercode drain{tail}` is a usage error. {cmd_drain.USAGE}")
            continue
        errors += [f"line {number}: `olivercode drain{tail}` names {repo}, which is not a repo with docs/backlog-config.json."
                   for repo in options["repos"] if cmd_drain.resolve_repo(repo) is None]
    return errors


def _repos(text: str, heads_down: bool) -> list[str]:
    """The repos that resolve in the drain commands of `text`, once each in order: those of heads down lines when `heads_down`, else of plain drains."""
    found = []
    for _number, name, _tail, words in commands(text):
        options = cmd_drain.parse_args(words) if name == "drain" else None
        if not options or ("hours" in options) != heads_down:
            continue
        found += [repo for repo in options["repos"] if repo not in found and cmd_drain.resolve_repo(repo) is not None]
    return found


def drain_repos(text: str) -> list[str]:
    """The repos of the plain `olivercode drain REPO` commands in `text`. A handoff that names no drain gets no watch line (#1434), and a heads down
    line is no plain drain, since that run starts and follows its own drains (#1652)."""
    return _repos(text, heads_down=False)


def headsdown_repos(text: str) -> list[str]:
    """The repos of the `olivercode drain REPO... --hours H` lines in `text`, each a heads down run's repo (#1668)."""
    return _repos(text, heads_down=True)


def drain_repo(text: str) -> str | None:
    """The repo of the first plain `olivercode drain REPO` in `text` that resolves, or None (#1434)."""
    repos = drain_repos(text)
    return repos[0] if repos else None


def read_prompt(project: str, folder: Path) -> str:
    """The next thread's first prompt. It names this launcher by path, since the `olivercode` first on PATH can be another checkout."""
    launcher = shlex.quote(str(Path(__file__).resolve().parents[1] / "olivercode"))
    return f"Run {launcher} handoff read {shlex.quote(project)} in {folder} and continue from its Next steps. Use that launcher for every olivercode command."


def next_thread_steps(project: str, folder: Path) -> list[str]:
    """The calls the writing thread makes to start the next one in the desktop app, with its name and the pin, and when to make none of them."""
    number, old, old_app = reserve_thread(project, session(), app_session())
    saving = session_reap.enabled()
    background = (f"This is the next {project} thread. The last one wrote a handoff with the goal, decisions, constraints and next steps. "
                  "Read it with the command in the prompt before any other work.")
    if saving:  # told before the file exists, since the old thread saves it only once its check ends (#1668)
        background += f" The last thread's replies after its handoff are saved to {session_reap.replies_path(project)} once it ends."
    steps = ['Card: initiation "user_asked" applies only when the owner\'s own words asked for the next session. If they did not, or the app refuses '
             "the start or would only propose it, keep working in this thread: propose no card, ask the owner nothing and skip every step below.",
             f'Start: call start_session with initiation "user_asked", title "{project} {number}", model sonnet, background "{background}" '
             f"and this prompt: {read_prompt(project, folder)}",
             "Detach: call detach_session for the new session, so it sits at the top level of the sidebar and not under this one.",
             "Pin: call set_pinned for the new session with pinned=true.",
             unpin_step(session(), app_session(), "once the new session has started, "),
             unpin_step(old, old_app) if old and old != session() else ""]
    save = (f", so the check saves that reply to {session_reap.replies_path(project)}" if saving else "")
    return [step for step in steps if step] + [
        "Background: after any land or validation this thread waits on has ended, stop the background commands it runs, except a drain or a heads down run, "
        "which keeps running. Let any helper or validation still running finish, and reply with its result" + save + ".",
        "Watch: once the new session starts, stop any `olivercode watch` this thread runs in the background, and with it every watch, monitor, timer and "
        "scheduled wake-up it started, so only the new one watches the drain. A watch that waits on a helper, a land or a validation stops only after that work ends."]


def write(project: str, draft: Path, folder: Path) -> int:
    try:
        text = draft.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"Refused: {draft} is not readable ({exc.strerror}).")
        return 1
    errors = command_errors(text)
    if errors:
        print(f"Refused: no handoff was written. {len(errors)} command(s) in {draft} would not run:")
        print("\n".join(errors))
        return 1
    folder.mkdir(parents=True, exist_ok=True)
    keep = next((p for p in handoffs(project, folder) if p.resolve() == draft.resolve()), None)
    target = keep or folder / f"{project}-handoff-{time.strftime('%Y-%m-%d')}.md"
    if keep is None:
        shutil.move(str(draft), target)
    for old in handoffs(project, folder):
        if old.resolve() != target.resolve():
            old.unlink()
    print(f"Handoff written: {target}. It is the only {project} handoff.")
    print("\n".join(next_thread_steps(project, folder)))
    return 0


def uncommitted(folder: Path) -> bool:
    """Whether `folder` is a git repo with uncommitted changes. A folder outside a repo has none."""
    return bool(gitfiles.run(folder, "status", "--porcelain", timeout=30).stdout.strip())


def retire(writer: str, writer_app: str, folder: Path, wrote: float, project: str) -> list[str]:
    """Record the writing thread, whose handoff for `project` was last written at `wrote`, as retired, start the check that ends its process and return
    the lines that offer its archive. Nothing is recorded and no line is returned when the reader
    is that thread, no app session is known, or an open owner-queue item names it. The owner is asked, so a refusal is final for that thread."""
    if not writer or not writer_app or writer == session() or writer_app == app_session():
        return []
    if {writer, writer_app} & {i["session"] for i in cmd_owner.open_items()}:
        return []
    with thread_state() as state:
        state["retired"][writer] = {"app": writer_app, "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "wrote": wrote, "project": project}
    session_reap.start(writer)
    if uncommitted(folder):
        return [f"Not archived: {folder} holds uncommitted git changes, so the old thread stays open."]
    remote = [f"Remote Control: only when the owner agrees to archive {writer_app}, call set_remote_control with session_id {writer_app} and enabled=false, "
              "before the archive call. A refusal, a declined approval or a permission denial is final, and no archive call follows."]
    return [*(remote if session_reap.enabled() else []),
            f"Archive: {writer_app} is retired. Only when the owner agrees to archive it, call archive_session once for {writer_app}. "
            "A refusal, a declined approval or a permission denial is final, and the old thread stays."]


def read(project: str, folder: Path) -> int:
    found = handoffs(project, folder)
    if not found:
        print(f"No {project} handoff in {folder}.")
        return 1
    text = found[0].read_text(encoding="utf-8")
    wrote = found[0].stat().st_mtime
    writer, writer_app = pending_writer(project)  # before claim_thread drops the reservation
    number, steps = claim_thread(project, session(), handoff=True)  # before the delete, so a failed save leaves the handoff for the next read
    sys.stdout.write(text)
    for path in found:  # a second one is stale, so it goes too and one handoff is never left behind
        path.unlink()
    print(f"\nHandoff read and deleted: {found[0].name}. No copy is kept.")
    archive = retire(writer, writer_app, folder, wrote, project)
    print("\n".join([DETACH_STEP, *(steps or [f'Thread: this one is "{project} {number}", and no new name is needed.']), *archive]))
    heads = headsdown_repos(text)
    for repo in drain_repos(text):
        if repo not in heads:
            print(f"Watch: run `olivercode watch {repo} --until-exit` in the background, so this thread wakes only when the drain ends. Never use Monitor for it.")
    for repo in heads:  # the run's own process restarts its drains, so the watch never uses --until-exit (#1668)
        print(f"Watch: run `olivercode watch {repo}` in the background. The heads down run restarts its own drains, so no chat starts one for it, "
              "and the run and its drains keep running.")
    replies = session_reap.replies_path(project)
    if replies.is_file() and replies.stat().st_mtime > wrote:  # saved by the old thread after its handoff (#1668)
        print(f"Replies: {replies} holds what the last {project} thread said after its handoff. Read it before continuing.")
    return 0


def command_handoff(argv: list[str]) -> int:
    folder = handoff_dir()
    if len(argv) == 3 and argv[0] == "write":
        return write(argv[1], Path(argv[2]).expanduser(), folder)
    if len(argv) == 2 and argv[0] == "read":
        return read(argv[1], folder)
    print(USAGE)
    return 1
