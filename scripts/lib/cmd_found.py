"""Launcher command `found`: the problems a session found, kept as one JSON line per change in ~/.olivercode/found.jsonl until each has a story or a stated reason.
`add` records one under the session id in CLAUDE_CODE_SESSION_ID, `done ID --story N | --reason TEXT` closes it, `list` prints the open ones, and the Stop hook holds a session's turn while one of its own is open."""

from __future__ import annotations

import os

from lib import failure_log, saved_state
from lib.cli import flags as _flags
from lib.owner_queue import found_path as path, holds_secret, items, now, save_found as save

USAGE = """Usage:
  olivercode found add "TEXT"
  olivercode found done ID --story N
  olivercode found done ID --reason "TEXT"
  olivercode found list"""


def open_items(session: str | None = None) -> list[dict]:
    """The open findings of the session, or of every session when it is None, in id order."""
    return [i for i in items(path()) if i["status"] == "open" and (session is None or i.get("session") == session)]


def _refuse(why: str) -> int:
    print(f"Refused: {why}. Nothing was written.")
    return 1


def command_found(argv: list[str]) -> int:
    sub, rest = (argv[0], argv[1:]) if argv else ("", [])
    if sub == "list" and not rest:
        print("\n".join(f"  #{i['id']} {i['text']} ({'session ' + i['session'] if i.get('session') else i.get('repo', '') + ' #' + str(i.get('story', ''))}, {i['created'][:10]})" for i in open_items()) or "No finding is open.")
        return 0
    if sub == "add" and len(rest) == 1:
        text, session = " ".join(rest[0].split()), os.environ.get("CLAUDE_CODE_SESSION_ID", "").strip()
        if not session:
            return _refuse("CLAUDE_CODE_SESSION_ID is not set, so the finding has no session to belong to")
        if not text or holds_secret(text):
            return _refuse("a finding holds some text and never a password, card number, key or code")
        try:
            nxt = save(text, session=session)
        except OSError:  # a sandbox that cannot write the list: the run saves the report's Found: lines instead
            return _refuse('the findings list cannot be written from this session, so a "Found:" line in your report is saved by the run')
        if nxt is None:  # the same words from this session are already listed
            print("That finding is already on the list.")
            return 0
        print(f"Recorded finding #{nxt}. Close it with `olivercode found done {nxt} --story N` or `--reason \"TEXT\"`.")
        return 0
    if sub == "done" and (parsed := _flags(rest, {"--story", "--reason"})) and len(parsed[1]) == 1 and parsed[1][0].isdigit():
        vals, target = parsed[0], int(parsed[1][0])
        story, reason = vals.get("--story", ""), " ".join(vals.get("--reason", "").split())
        if ("--story" in vals) == ("--reason" in vals):
            return _refuse("close a finding with a story or a reason, one of them and not both")
        if "--story" in vals and not story.isdigit():
            return _refuse("--story takes a story number")
        if "--reason" in vals and (not reason or holds_secret(reason)):
            return _refuse("a reason holds some text and never a password, card number, key or code")
        with failure_log.locked(path()):
            if target not in {i["id"] for i in open_items()}:
                print(f"No open finding #{target}.")
                return 1
            saved_state.append(path(), {"id": target, "status": "done", "closed": now().isoformat(timespec="seconds"),
                                        **({"story": int(story)} if story else {"reason": reason})})
        print(f"Closed finding #{target}")
        return 0
    print(USAGE)
    return 1
