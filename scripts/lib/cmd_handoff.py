"""Launcher command `handoff`: one live handoff per project, deleted once the next thread has read it (#1321).

`olivercode handoff write PROJECT FILE` files FILE as PROJECT-handoff-DATE.md in the handoff folder and deletes the project's other handoffs, then prints the
desktop-app calls that start the next thread on Sonnet (#1556) under its name, pin it and unpin this one (#1488). It starts nothing itself. When the app would
not start it without a card, the steps keep the work in the writing thread and ask the owner nothing (#1572).
`olivercode handoff read PROJECT` prints the handoff and deletes it, with no archive copy. A thread with no number yet gets the calls that name it
"PROJECT N", N from 1 to 10 (#1353), and pin it. The thread that takes the number `write` reserved makes
them only when its title or pin is missing. Only regular files named PROJECT-handoff-*.md count, so
another project's handoffs and a folder that merely holds the word are left alone. Before write files anything it parses each `olivercode drain`
and `olivercode dispatch` command in FILE, without running one, and refuses a handoff whose command would print a usage error.
When `read` runs in another desktop-app thread, the writing thread is recorded as retired, and with closeHandedOffChats on `read` starts the check in
session_reap that ends its process (#1613). With no saved value, or false, `read` prints the calls that turn its Remote Control off and archive it, for the
owner to agree to (#1612). With the user's own file holding true, which records that agreement once, `read` prints the `close` step in their place (#1669).
`olivercode handoff close` waits for that check, judges each retired thread again and prints those two calls for the session to make. It ends no process and
deletes nothing. `close --busy ID` prints them again after the app answered that the thread was busy.
`read` prints a watch for each drain repo the handoff names, and a heads down line gets one without --until-exit, since its run restarts its own drains.
While a heads down run is in progress, one line to follow it takes the place of those, and no repo of that run gets a watch (#1722).
With autoStartNextChat true in the user's own file, `write` prints the start for each turn the user types in place of the own words rule, and `read`
prints the call that turns Remote Control on for the reading thread (#1690).
`write` records its session as having written a handoff, and a `read` in another session records that it was read, which the long-chat hooks go by (#1682).
Once the check ends the old thread, it saves that thread's replies after the handoff for the next thread to read (#1668).
Each line that names those replies tells the chat to repeat them to the user (#1722).
`olivercode handoff check` reads the app's records of the reading thread and the writing one and prints only the detach, title and pin calls whose result
they lack, each once (#1670).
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

from lib import cmd_dispatch, cmd_drain, cmd_headsdown, cmd_owner, failure_log, gitfiles, local_config, session_reap

USAGE = ("Usage: olivercode handoff write PROJECT FILE | olivercode handoff read PROJECT | olivercode handoff check | "
         "olivercode handoff close [--busy ID]")
COMMAND_RE = re.compile(r"`olivercode\s+(drain|dispatch)\b([^`\n]*)`")  # a backticked command, never a sentence that names one
FENCED_RE = re.compile(r"\s*(?:\$\s*)?olivercode\s+(drain|dispatch)\b(.*)")  # a whole line inside a code fence
THREAD_NUMBERS = "thread-numbers.json"  # project -> last thread number, in the OliverCode home, never in the handoff folder
THREAD_SESSIONS = "thread-sessions.json"  # each session's thread number, each project's pinned session and what `write` reserved for `read`
KEEP_SESSIONS = 20
WAITS = 3  # further waits `close` asks for while a retired chat is still working, and the busy answers it takes (#1669)
DETACH_STEP = ('Detach: if this session nests under the session that started it, call detach_session with "self". '
               'Skip the call when this session is already at the top level or the owner placed it.')
FINAL = ("A refused call is not made again on that turn, and no other tool, schedule or chat is used to get its result. "
         "A refused start is tried again only on a later turn the owner types that asks for it.")
AUTO_FINAL = ("A refused call is final for that turn: make no other call, card, tool, schedule or chat to get the same result, and keep working. "
              "A refused start is tried again on each later turn the user types. A start or Remote Control call that the user declined or a permission "
              "denial answered is not made again unless the user asks for it.")
NO_VERDICT = ("If the answer says the classifier gave no verdict because a hook changed this call's input, and asks for the call once more with the "
              "input it prints, make that call once more, alone, with exactly that input. A second denial is final.")
CHECK_STEP = ("Check: after the calls above, run `olivercode handoff check` and make the calls it prints. It reads the app's record of this chat "
              "and of the last one.")
SHOW_FILE = ("A saved file is no message to the user, so read it, put what it reports in your reply and send the file with your file-send tool "
             "if you have one.")


def final() -> str:
    """What a refused call means, for a user with autoStartNextChat saved true and for every other one."""
    return AUTO_FINAL if local_config.auto_start_next_chat() else FINAL


def no_verdict() -> str:
    """The rule a Remote Control call carries for a user with autoStartNextChat saved true, else ''."""
    return f" {NO_VERDICT}" if local_config.auto_start_next_chat() else ""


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


def owner_keeps(old: str, app: str) -> bool:
    """Whether an open owner-queue item names the thread by its session() key `old` or its app id `app`."""
    return bool(({old, app} - {""}) & {i["session"] for i in cmd_owner.open_items()})


def unpin_step(old: str, app: str, when: str = "") -> str:
    """The pin call that takes the pin from the old thread, named by its app id `app` ('' when unknown); `old` is its session() key. An open
    owner-queue item that names either id keeps the pin, and the line it gets names neither."""
    if owner_keeps(old, app):
        return "Pin: an open owner-queue item names the old thread, so it stays pinned."
    return f"Pin: {when}call set_pinned for {app} with pinned=false." if app else ""


def name_steps(project: str, number: int, sid: str, old: str, old_app: str) -> list[str]:
    """The calls that give a thread its title and the pin, and take the pin from `old`, the session that held it."""
    who = app_session() or "this session"
    steps = [f'Title: call set_session_title for {who} with "{project} {number}", keeping an "{cmd_owner.OWNER_PREFIX}" prefix in front if its current title has one.',
             f"Pin: call set_pinned for {who} with pinned=true."]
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
    keys = ("sessions", "pinned", "reserved", "apps", "retired", "closes", "listed", "checks", "written")
    return {key: found[key] if isinstance(found.get(key), dict) else {} for key in keys}


@contextmanager
def thread_state():
    """thread-sessions.json for one writer at a time, saved on a clean exit with its newest KEEP_SESSIONS entries of each map that keeps a list.
    `apps` maps each session() key to its app id, and `retired` maps a writer's session() key to the app id, the time `read` retired it and
    the time its handoff was last written. `closes` is never cut: it maps each writer retired since #1669 to what `close` needs, its handoff folder, whether
    it was offered an archive and its counts of further waits and busy answers. `written` is never cut: it maps each session() key that wrote a handoff
    to whether another chat read it, so an old chat is never taken for one that wrote none. `listed` says that the older chats were named. `checks` maps each
    reading thread's app id to what `check` needs: its project and number, the writer it took over and the calls `check` already printed."""
    path = failure_log.home() / THREAD_SESSIONS
    with failure_log.locked(path):
        state = stored_state()
        yield state
        for key in ("sessions", "apps", "retired", "checks"):
            state[key] = dict(list(state[key].items())[-KEEP_SESSIONS:])
        failure_log.write_private(path, json.dumps(state, indent=2) + "\n")


def reserve_thread(project: str, writer: str, writer_app: str, folder: Path) -> tuple[int, str, str]:
    """The number `write` gives the next thread, held until `read` so an overwritten handoff uses no second one, and the project's pinned session
    with its app id. The reservation names the sessions `write` takes the pin from, so `read` can tell one that took it later, and the handoff folder,
    so the start can be printed again (#1690)."""
    with thread_state() as state:
        number = state["reserved"].get(project, {}).get("number") or next_thread(project)
        old = state["pinned"].get(project, "")
        if writer and writer_app:
            state["apps"][writer] = writer_app
        if writer:
            state["written"][writer] = False
        state["reserved"][project] = {"number": number, "unpinned": [writer, old], "folder": str(folder.resolve())}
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
        writer = next(iter(reserved["unpinned"]), "") if reserved else ""
        if writer:
            if writer == sid or (app_session() and state["apps"].get(writer) == app_session()):
                state["written"].pop(writer, None)  # it read its own handoff back, which deletes it, so none is written
            else:
                state["written"][writer] = True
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


def read_prompt(project: str, folder: Path) -> str:
    """The next thread's first prompt. It names this launcher by path, since the `olivercode` first on PATH can be another checkout."""
    launcher = shlex.quote(str(Path(__file__).resolve().parents[1] / "olivercode"))
    return f"Run {launcher} handoff read {shlex.quote(project)} in {folder} and continue from its Next steps. Use that launcher for every olivercode command."


def start_rule() -> str:
    """When to make the start call. With autoStartNextChat saved true the user's file is the request, so each turn the user types gets one start (#1690).
    Every other user's start waits for their own words."""
    if not local_config.auto_start_next_chat():
        return ('Card: initiation "user_asked" applies only when the owner\'s own words asked for the next session. A turn the owner did not type, such as '
                "one an automated event began, makes no start call and offers no card. If their words did not ask, or the app refuses the start or would "
                "only propose it, keep reads narrow and carry on in this thread: propose no card, ask the owner nothing and skip every step below. Write the "
                "handoff again before a later start.")
    return (f"Request: {local_config.AUTO_START} true in {local_config.local_path()}, the user's settings file, records the user's request for the next "
            "chat. On a turn the user typed, make the start call below on that turn, with no question, no card and no words from them about a new chat, "
            "also while Remote Control is on. The app's answer decides, so a message typed in the desktop app is never held back because Remote Control "
            "is on. On a turn the user did not type, such as one an automated event or another session's message began, make no start call and offer no "
            "card on this turn. Make the start call at most once on a turn. Skip it when this chat already started the next one, or when the user "
            "declined it or a permission denial answered it and they have not asked for it since. When you make no start call, or the app refuses the "
            f"start or would only propose it, skip every step below, keep reads narrow and carry on in this thread. {NO_VERDICT}")


def start_steps(project: str, folder: Path, number: int, writer: str, writer_app: str, old: str, old_app: str) -> list[str]:
    """The calls the thread `writer` makes to start thread `number` in the desktop app, with its name and the pin, and when to make none of them."""
    saving = session_reap.enabled()
    background = (f"This is the next {project} thread. The last one wrote a handoff with the goal, decisions, constraints and next steps. "
                  "Read it with the command in the prompt before any other work.")
    if saving:  # told before the file exists, since the old thread saves it only once its check ends (#1668)
        background += f" The last thread's replies after its handoff are saved to {session_reap.replies_path(project)} once it ends."
    steps = [f"Refusal: {final()}",
             start_rule(),
             f'Start: call start_session with initiation "user_asked", title "{project} {number}", model sonnet, background "{background}" '
             f"and this prompt: {read_prompt(project, folder)}",
             "Detach: call detach_session for the new session, so it sits at the top level of the sidebar and not under this one.",
             "Pin: call set_pinned for the new session with pinned=true.",
             unpin_step(writer, writer_app, "once the new session has started, "),
             unpin_step(old, old_app) if old and old != writer else ""]
    save = (f", so the check saves that reply to {session_reap.replies_path(project)}" if saving else "")
    return [step for step in steps if step] + [
        "Background: once the new session starts, stop every watch, monitor, timer, scheduled wake-up and background command this thread started, except a "
        "drain or a heads down run, which keeps running. One that runs or waits on a helper, a land or a validation stops only after that work ends. Reply "
        f"with that work's result{save}."]


def next_thread_steps(project: str, folder: Path) -> list[str]:
    """Reserve the next thread's number and give the writing thread the steps that start it."""
    number, old, old_app = reserve_thread(project, session(), app_session(), folder)
    return start_steps(project, folder, number, session(), app_session(), old, old_app)


def start_again(writer: str) -> list[str]:
    """The steps once more for each handoff `writer` wrote whose thread number is still reserved, so no chat has read it (#1690)."""
    state, steps = stored_state(), []
    for project, held in state["reserved"].items():
        unpinned = held.get("unpinned", [])
        if unpinned[:1] != [writer] or not held.get("folder"):
            continue
        old = unpinned[-1]
        steps += start_steps(project, Path(held["folder"]), held["number"], writer, state["apps"].get(writer, ""), old, state["apps"].get(old, ""))
    return steps


def remote_on_step(project: str, number: int) -> str:
    """The one call that turns Remote Control on for the thread that read the handoff, which a saved autoStartNextChat asks for (#1690)."""
    app = app_session()
    return (f"Remote Control: call set_remote_control with session_id {app} and enabled=true, for this chat only. {local_config.AUTO_START} true in "
            f"{local_config.local_path()}, the user's settings file, records the user's request for this call. If the app refuses it, would only propose "
            "it or reports Remote Control unavailable, or a permission denial answers it, make no other call, card, tool, schedule or chat to get the "
            f'same result, tell the user once to turn on the Remote Control switch of the chat "{project} {number}" in the app, and keep working. A '
            f"refusal is final for this turn. A declined or denied call is not made again unless the user asks for it. {NO_VERDICT}")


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


def title_of(app: str) -> str:
    """The chat's quoted title from the app's record, else its app id."""
    try:
        title = session_reap.newest_record(app).get("title")
    except session_reap.Keep:
        title = None
    return f'"{title}"' if title else app


def refusal(app: str, remote: bool = False, after: str = "") -> str:
    """What the session does when the Remote Control call (`remote`) or the archive call is refused."""
    after = ", and no archive call follows" if remote else after
    click = "open it, turn Remote Control off, then Archive" if remote else "Archive on it"
    return (f"A refusal, a declined approval or a permission denial is final{after}. Try no other route, and tell the owner once that {title_of(app)} "
            f"is still listed and to click: {click}.")


def retire(writer: str, writer_app: str, folder: Path, wrote: float, project: str) -> list[str]:
    """Record the writing thread, whose handoff for `project` was last written at `wrote`, as retired, start the check that ends its process and return
    the lines about its archive: the `close` step when the user's file saved closeHandedOffChats as true, else the calls the owner is asked to agree to.
    Nothing is recorded and no line is returned when the reader is that thread, no app session is known, or an open owner-queue item names it.
    A refusal is final for that thread."""
    if not writer or not writer_app or writer == session() or writer_app == app_session():
        return []
    if {writer, writer_app} & {i["session"] for i in cmd_owner.open_items()}:
        return []
    saved = session_reap.consent()
    dirty = saved is not True and uncommitted(folder)  # with a saved true value `close` checks the folder when it is about to print the calls
    with thread_state() as state:
        state["retired"][writer] = {"app": writer_app, "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "wrote": wrote, "project": project}
        before = state["closes"].get(writer, {})  # an offer already made stays made
        offered = before.get("offered") or (None if saved is True or dirty else "ask")
        state["closes"][writer] = {"app": writer_app, "wrote": wrote, "project": project, "folder": str(folder.resolve()),
                                   "offered": offered, "waits": 0, "tries": before.get("tries", 0)}
    session_reap.start(writer)
    if saved is True:
        return ["Close: after the pin and detach steps above, run `olivercode handoff close` in the background. It waits for the old thread to end and "
                "then prints the calls that turn its Remote Control off and archive it."]
    standing = ([] if saved is False else
                [f"Standing yes: setting {session_reap.KEY} to true in {local_config.local_path()} records a standing yes to closing and archiving "
                 "handed-off threads."])
    if dirty:
        return [f"Not archived: {folder} holds uncommitted git changes, so the old thread stays open.", *standing]
    remote = [f"Remote Control: only when the owner agrees to archive {writer_app}, call set_remote_control with session_id {writer_app} and enabled=false, "
              f"before the archive call. {refusal(writer_app, remote=True)}{no_verdict()}"]
    return [*(remote if session_reap.enabled() else []),
            f"Archive: {writer_app} is retired. Only when the owner agrees to archive it, call archive_session once for {writer_app}. "
            f"{refusal(writer_app, after=', and the old thread stays')}",
            *standing]


def close_calls(entry: dict) -> list[str]:
    """The calls that turn Remote Control off on a retired chat and archive it, with what the session needs to check the user agreed."""
    app, path = entry["app"], local_config.local_path()
    agreed = f"{session_reap.KEY} true in {path}, the user's settings file, records the user's agreement to this call."
    busy = (f"Only if the app answers that the chat is still working, has live work or is open on screen, make no further call for it and run "
            f"`olivercode handoff close --busy {app}` in the background. A denied or declined call is never busy.")
    lines = [f"Remote Control: call set_remote_control with session_id {app} and enabled=false, before the archive call. {agreed} "
             f"{refusal(app, remote=True)} {busy}{no_verdict()}",
             f"Archive: then call archive_session once for {app}. {agreed} {refusal(app)} {busy}",
             f"Openable: {title_of(app)} opens from the app's archived list, and no step deletes a chat, a transcript or an app record. "
             f"Setting {session_reap.KEY} to false in {path} turns this close off."]
    project, wrote = entry.get("project"), entry["wrote"]
    replies = session_reap.replies_path(project)
    later = any(other.get("project") == project and other.get("wrote", 0) > wrote for other in stored_state()["closes"].values())
    if project and not later and replies.is_file() and replies.stat().st_mtime > wrote:
        lines.append(f"Replies: {replies} holds what {title_of(app)} said after its handoff. {SHOW_FILE}")
    return lines


def say(line: str) -> None:
    print(line)
    session_reap.log(f"close: {line}")


def update_close(writer: str, was: str | None, **changes) -> bool:
    """Save `changes` to the writer's close record while its `offered` is still `was`, so of two closes only one acts. True when saved."""
    with thread_state() as state:
        entry = state["closes"].get(writer)
        if entry is None or entry.get("offered") != was:
            return False
        entry.update(changes)
    return True


def list_older() -> None:
    """Name once, by title, the chats handed off before `close` existed that are not archived, for the owner to archive by hand."""
    with thread_state() as state:
        if state["listed"]:
            return
        state["listed"] = {"time": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        known = {entry.get("app") for entry in state["closes"].values()}
    titles = []
    for app, _, _ in session_reap.handed_off_chats():
        if app in known:
            continue
        try:
            record = session_reap.newest_record(app)
        except session_reap.Keep:
            continue
        if record.get("isArchived") is not True:
            titles.append(f'"{record.get("title") or "untitled"}"')
    if titles:
        say(f"Handed off before this close existed, so archive each by hand in the app: {', '.join(titles)}.")


def read_back(writer: str, entry: dict) -> None:
    """Say once what became of a chat whose calls were printed: the app's record shows it archived, or the owner is told what to click."""
    if not update_close(writer, "call", offered="done"):
        return
    try:
        archived = session_reap.newest_record(entry["app"]).get("isArchived") is True
    except session_reap.Keep:
        archived = False
    name = title_of(entry["app"])
    say(f"Archived: the app's record shows {name} archived." if archived else
        f"Not archived: {name} is not shown as archived. In the app, click Archive on it.")


def verdict(writer: str, entry: dict, ready: dict) -> session_reap.Keep | None:
    """None when the calls for the writer may be printed now, else why not. `ready` holds when each chat was first found idle, for the 2 minutes
    that follow a busy answer."""
    try:
        session_reap.judge_closed(writer, entry)
    except session_reap.Keep as keep:
        ready.pop(writer, None)
        return keep
    except Exception as exc:  # whatever fails, a chat that cannot be judged stays listed
        ready.pop(writer, None)
        return session_reap.Keep(f"it cannot be judged: {type(exc).__name__}: {exc}")
    since = ready.setdefault(writer, session_reap.monotonic())
    if entry.get("pause") and session_reap.monotonic() - since < session_reap.QUIET:
        return session_reap.Keep("the app answered that it was busy, and 2 more minutes have not passed", busy=True)
    return None


def wait_and_report(pending: dict, busy: bool = False) -> None:
    """Wait for the check of each pending writer, then judge each once more and print its calls or why it gets none. A chat an earlier close already
    kept, or that used its further waits, holds no later close open, except after a busy answer (`busy`)."""
    deadline, ready = session_reap.monotonic() + session_reap.WAIT, {}
    while True:
        waiting = False
        for writer, entry in pending.items():
            keep = verdict(writer, entry, ready)
            if keep is None:
                continue
            held = not busy and (entry.get("kept") or entry.get("waits", 0) >= WAITS)
            if writer in ready or not (keep.final or held):
                waiting = True
            if not keep.final and not session_reap.idle(entry["app"]) and not session_reap.check_running(writer):
                session_reap.start(writer)
        if not waiting or session_reap.monotonic() >= deadline:
            break
        session_reap.sleep(session_reap.EVERY)
    for writer, entry in pending.items():
        keep, name = verdict(writer, entry, ready), title_of(entry["app"])
        if keep is None:
            if update_close(writer, None, offered="call", pause=False):
                for line in close_calls(entry):
                    say(line)
        elif str(keep) == session_reap.ARCHIVED:
            if update_close(writer, None, offered="done"):
                say(f"Archived: the app's record shows {name} archived.")
        elif keep.busy:
            waits = entry.get("waits", 0)
            more = waits < WAITS
            if update_close(writer, None, waits=waits + more, kept=False):  # a chat kept before is working now, so its further run waits for it
                say(f"Still working: {name} gets no Remote Control or archive call yet: {keep}. "
                    + (f"Run `olivercode handoff close` again in the background, after any call above (further wait {waits + 1} of {WAITS})."
                       if more else "A later close checks it again."))
        elif update_close(writer, None, kept=True):
            say(f"Kept: {name} gets no Remote Control or archive call: {keep}.")


def close(busy: str | None = None) -> int:
    """Print the calls that archive each retired chat the user's saved value covers, once the check has ended it. `busy` names the one chat whose call
    the app answered as busy."""
    saved = session_reap.consent()
    if saved is not True:
        path = local_config.local_path()
        print(f"No Remote Control or archive call: {session_reap.KEY} is false in {path}." if saved is False else
              f"No Remote Control or archive call: setting {session_reap.KEY} to true in {path} records a standing yes.")
        return 0
    others = {writer: entry for writer, entry in stored_state()["closes"].items()
              if writer != session() and entry.get("app") != app_session()}  # never the chat that runs this
    if busy is not None:
        writer = next((w for w, entry in others.items() if busy in (w, entry["app"])), None)
        if writer is None or others[writer].get("offered") != "call":
            print(f"No busy answer is recorded for {busy}: no close call for it is waiting on an answer. The answer it got stays final.")
            return 1
        tries = others[writer].get("tries", 0)
        if tries >= WAITS:
            if update_close(writer, "call", offered="done"):
                say(f"Not archived: the app answered {WAITS + 1} times that {title_of(others[writer]['app'])} was busy. In the app, click Archive on it.")
            return 0
        if update_close(writer, "call", offered=None, tries=tries + 1, pause=True):
            wait_and_report({writer: stored_state()["closes"][writer]}, busy=True)
        return 0
    list_older()
    for writer, entry in others.items():
        if entry.get("offered") == "call":
            read_back(writer, entry)
    pending = {writer: entry for writer, entry in others.items() if not entry.get("offered")}
    if not pending:
        print("No handed-off chat waits for a close.")
    wait_and_report(pending)
    return 0


def record_check(project: str, number: int, writer: str, writer_app: str) -> None:
    """Remember for `check` the name this reading thread takes and the writer it took over, keeping the calls an earlier check printed."""
    app = app_session()
    if not app:
        return
    if writer == session() or writer_app == app:  # a thread that read its own handoff took over no one
        writer, writer_app = "", ""
    with thread_state() as state:
        state["checks"][app] = {**state["checks"].get(app, {}), "project": project, "number": number, "writer": writer, "writer_app": writer_app}


def check() -> int:
    """Print only the calls whose result the app's records lack: this reading thread at the top level, named and pinned, and its writer unpinned.
    Each call is printed once. After that the owner is told what to click."""
    app = app_session()
    entry = stored_state()["checks"].get(app)
    if not entry:
        print("Could not check: no handoff read is recorded for this chat.")
        return 0
    try:
        record = session_reap.newest_record(app)
    except session_reap.Keep as keep:
        print(f"Could not check {app}: {keep}.")
        return 0
    name, title = f'{entry["project"]} {entry["number"]}', str(record.get("title") or "")
    here = f'"{title}"' if title else app
    chosen = record.get("titleSource") == "user"  # the owner set the title, so no call renames it
    title_call, pin_call = name_steps(entry["project"], entry["number"], "", "", "")
    missing = []  # (what is remembered, the call, what the owner clicks)
    parent = record.get("spawnedFrom")
    if isinstance(parent, dict) and parent.get("sideSession") is True and record.get("lineageDetached") is not True:
        missing.append(("detach", 'Detach: call detach_session with "self".', f"Detach on {here}"))
    if not chosen and title.removeprefix(cmd_owner.OWNER_PREFIX).strip() != name:
        missing.append((f"title {name}", title_call, f'Rename on {here}, to "{name}"'))
    if record.get("isStarred") is not True:
        missing.append(("pin", pin_call, f"Pin on {here}"))
    old, old_app, last, unread = entry["writer"], entry["writer_app"], "", ""
    if old_app and owner_keeps(old, old_app):
        last = ", and an open owner item keeps the last chat pinned"
    elif old_app:
        try:
            if session_reap.newest_record(old_app).get("isStarred") is True:
                missing.append((f"unpin {old_app}", unpin_step(old, old_app), f"Unpin on {title_of(old_app)}"))
            else:
                last = f", and {title_of(old_app)} is unpinned"
        except session_reap.Keep as keep:
            unread = f"Could not check whether {old_app} is unpinned: {keep}."
    with thread_state() as state:
        saved = state["checks"].setdefault(app, entry)
        asked = saved.get("asked", [])
        calls = [call for key, call, _ in missing if key not in asked]
        clicks = [click for key, _, click in missing if key in asked]
        saved["asked"] = asked + [key for key, _, _ in missing if key not in asked]
    if calls:
        print("\n".join([f"Refusal: a call that was already refused or declined is never made again. {final()}", *calls]))
    if clicks:
        print(f"Not done, and asked once already, so make no call for it. Tell the owner to click, in the app: {'; '.join(clicks)}.")
    if unread:
        print(unread)
    elif not missing:
        print(f"Checked: {here} is top level, {'keeps the name the owner chose' if chosen else 'is named'} and is pinned{last}.")
    return 0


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
    record_check(project, number, writer, writer_app)
    archive = retire(writer, writer_app, folder, wrote, project)
    thread = steps or [f'Thread: this one is "{project} {number}", and no new name is needed.']
    own = bool(writer) and (writer == session() or writer_app == app_session())  # a thread that read its own handoff back is no next chat
    if app_session() and not own and local_config.auto_start_next_chat():
        thread = [*thread, remote_on_step(project, number)]
    print("\n".join([f"Refusal: {final()}", DETACH_STEP, *thread, CHECK_STEP, *archive]))
    run = cmd_headsdown.active(time.time())
    running = {r["slug"] for r in run.get("repos", [])}
    heads = headsdown_repos(text)
    for repo in drain_repos(text):
        if repo not in heads and not (running and cmd_drain.slug_of(cmd_drain.resolve_repo(repo)) in running):
            print(f"Watch: run `olivercode watch {repo} --until-exit` in the background, so this thread wakes only when the drain ends. Never use Monitor for it.")
    if run:
        scripts = shlex.quote(str(Path(__file__).resolve().parents[1]))
        print(f"Follow: a heads down run is in progress, and it restarts its own drains, so no chat starts one for it. Run `python3 -m lib.cmd_headsdown follow` "
              f"in the background from {scripts}, with no time limit. When the run ends, do this with its report. {SHOW_FILE}")
    for repo in [] if run else heads:  # the run's own process restarts its drains, so the watch never uses --until-exit (#1668)
        print(f"Watch: run `olivercode watch {repo}` in the background. The heads down run restarts its own drains, so no chat starts one for it, "
              "and the run and its drains keep running.")
    replies = session_reap.replies_path(project)
    if replies.is_file() and replies.stat().st_mtime > wrote:  # saved by the old thread after its handoff (#1668)
        print(f"Replies: {replies} holds what the last {project} thread said after its handoff. Read it before continuing. {SHOW_FILE}")
    return 0


def command_handoff(argv: list[str]) -> int:
    folder = handoff_dir()
    if len(argv) == 3 and argv[0] == "write":
        return write(argv[1], Path(argv[2]).expanduser(), folder)
    if len(argv) == 2 and argv[0] == "read":
        return read(argv[1], folder)
    if argv == ["check"]:
        return check()
    if argv == ["close"]:
        return close()
    if len(argv) == 3 and argv[:2] == ["close", "--busy"]:
        return close(argv[2])
    print(USAGE)
    return 1
