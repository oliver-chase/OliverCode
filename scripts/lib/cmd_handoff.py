"""Launcher command `handoff`: one live handoff per project, deleted once the next thread has read it (#1321).

`olivercode handoff write PROJECT FILE` files FILE as PROJECT-handoff-DATE.md in the handoff folder and deletes the project's other handoffs, then prints the
desktop-app calls that start the next thread on Sonnet (#1556) under its name, pin it and unpin this one (#1488). It starts nothing itself. When the app would
not start it without a card, the steps keep the work in the writing thread and ask the owner nothing (#1572).
`olivercode handoff read PROJECT` prints the handoff and deletes it, with no archive copy. A thread with no number yet gets the calls that name it
"PROJECT N", N from 1 to 10 (#1353), and pin it. The thread that takes the number `write` reserved makes
them only when its title or pin is missing. Only regular files named PROJECT-handoff-*.md count, so
another project's handoffs and a folder that merely holds the word are left alone. Before write files anything it parses each `olivercode drain`
and `olivercode dispatch` command in FILE, without running one, and refuses a handoff whose command would print a usage error.
`read` prints a watch for each drain repo the handoff names, and a heads down line gets one without --until-exit, since its run restarts its own drains.
While a heads down run is in progress, one line to follow it takes the place of those, and no repo of that run gets a watch (#1722).
With autoStartNextChat true in the user's own file, `write` prints the start for each turn the user types in place of the own words rule, and `read`
prints the call that turns Remote Control on for the reading thread (#1690).
`write` records its session as having written a handoff, and a `read` in another session records that it was read, which the long-chat hooks go by (#1682).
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

USAGE = "Usage: olivercode handoff write PROJECT FILE | olivercode handoff read PROJECT | olivercode handoff check"
COMMAND_RE = re.compile(r"`olivercode\s+(drain|dispatch)\b([^`\n]*)`")  # a backticked command, never a sentence that names one
FENCED_RE = re.compile(r"\s*(?:\$\s*)?olivercode\s+(drain|dispatch)\b(.*)")  # a whole line inside a code fence
THREAD_NUMBERS = "thread-numbers.json"  # project -> last thread number, in the OliverCode home, never in the handoff folder
THREAD_SESSIONS = "thread-sessions.json"  # each session's thread number, each project's pinned session and what `write` reserved for `read`
KEEP_SESSIONS = 20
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
    keys = ("sessions", "pinned", "reserved", "apps", "retired", "closes", "checks", "written")
    return {key: found[key] if isinstance(found.get(key), dict) else {} for key in keys}


@contextmanager
def thread_state():
    """thread-sessions.json for one writer at a time, saved on a clean exit with its newest KEEP_SESSIONS entries of each map that keeps a list.
    `apps` maps each session() key to its app id, and `retired` maps a writer's session() key to the app id, the time it was retired and the time its
    handoff was last written, for session_reap. `closes` is read by session_reap too and is never cut. `written` is never cut: it maps each session() key
    that wrote a handoff to whether another chat read it, so an old chat is never taken for one that wrote none. `checks` maps each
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
    writer, writer_app = pending_writer(project)  # before claim_thread drops the reservation
    number, steps = claim_thread(project, session(), handoff=True)  # before the delete, so a failed save leaves the handoff for the next read
    sys.stdout.write(text)
    for path in found:  # a second one is stale, so it goes too and one handoff is never left behind
        path.unlink()
    print(f"\nHandoff read and deleted: {found[0].name}. No copy is kept.")
    record_check(project, number, writer, writer_app)
    thread = steps or [f'Thread: this one is "{project} {number}", and no new name is needed.']
    own = bool(writer) and (writer == session() or writer_app == app_session())  # a thread that read its own handoff back is no next chat
    if app_session() and not own and local_config.auto_start_next_chat():
        thread = [*thread, remote_on_step(project, number)]
    print("\n".join([f"Refusal: {final()}", DETACH_STEP, *thread, CHECK_STEP]))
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
    return 0


def command_handoff(argv: list[str]) -> int:
    folder = handoff_dir()
    if len(argv) == 3 and argv[0] == "write":
        return write(argv[1], Path(argv[2]).expanduser(), folder)
    if len(argv) == 2 and argv[0] == "read":
        return read(argv[1], folder)
    if argv == ["check"]:
        return check()
    print(USAGE)
    return 1
