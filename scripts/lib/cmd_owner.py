"""Launcher command `owner`: the one queue of steps only the owner can take.

~/.olivercode/owner-queue.jsonl (OLIVERCODE_HOME overrides the folder) holds one JSON line per change:

    {"id": 1, "created": "...", "session": "SID", "step": "...", "command": "...", "error": "...", "status": "open"}

A step is queued with the command the session ran and the error it returned, marked a decision the session
could not make, or prepared to its final screen: the signed-in browser tab where only the owner's secret and submit
remain, what happens after submit and how to check the result. A secret in any field is refused. `done ID` appends a line with the same id and status done, and the latest line per id wins.
With `--answer` that line keeps the owner's answer, and the story a heads down run's question is about is judged once more.
Daily maintenance closes its own lines once it no longer reports them.
`summary` prints the open steps grouped by kind, and `done KIND --answer TEXT` answers every open step of a kind at once. `done ID|KIND --always ACTION` also writes a standing rule that applies ACTION to that kind.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lib import failure_log, saved_state
from lib.cli import flags as _flags

USAGE = """Usage:
  olivercode owner add --session SID --step "TEXT" (--command "CMD" --error "ERROR" | --decision)
  olivercode owner add --session SID --step "TEXT" --tab URL --after "WHAT HAPPENS AFTER SUBMIT" [--check "HOW TO VERIFY"]
  olivercode owner list
  olivercode owner done ID|KIND [--answer "TEXT"] [--always ACTION]
  olivercode owner summary"""
WEEK = timedelta(days=7)
KEEP_CLOSED = timedelta(days=30)  # a closed question is dropped after this


def path() -> Path:
    return failure_log.home() / "owner-queue.jsonl"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _read() -> tuple[list[dict], list[str]]:
    """The queue's rows, and the lines it cannot read, which stay in the file."""
    p = path()
    if not p.is_file():
        return [], []
    rows, unread = [], []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            item = None
        if isinstance(item, dict) and isinstance(item.get("id"), int):
            rows.append(item)
        elif line.strip():
            unread.append(line)
    return rows, unread


def _lines() -> list[dict]:
    return _read()[0]


def _append(item: dict) -> None:
    saved_state.append(path(), item)


_FIX = re.compile(r"Fix: `?([^`]+?)`?\.?\s*$")  # the command a step's trailing `Fix:` names


def items() -> list[dict]:
    """The latest line per id, in id order. A done line keeps the step, command and error of the
    line it closes. A step with no recommendation takes the command its `Fix:` names as its
    recommendation, so the owner and an autonomous run read the same fix."""
    latest: dict[int, dict] = {}
    for line in _lines():
        latest[line["id"]] = {**latest.get(line["id"], {}), **line}
    out = [latest[i] for i in sorted(latest)]
    for item in out:
        if not item.get("recommend") and (fix := _FIX.search(str(item.get("step", "")))):
            item["recommend"] = fix.group(1)
    return out


# A password, key, token or one-time code written into a field, or a card number, which no agent ever types or stores (#635). The
# keyword needs a non-letter before it, so a repo name such as OliverCode: is not read as a code (#973). A bare "code" is no keyword:
# "exit code: 1" is a failed command, so only "verification code" and the otp forms count.
_KEYWORD = re.compile(r"(?<![A-Za-z])(?:password|passwd|passcode|pwd|secret|token|api[_-]?key|otp(?:[ _-]?code)?|(?:verification|security|auth|sms|one[- ]time)[ _-]?code|cvv)\s*[=:]\s*\S", re.IGNORECASE)
_DIGITS = re.compile(r"\b(?:\d[ -]?){13,19}\b")


def _luhn(number: str) -> bool:
    digits = [int(c) for c in number if c.isdigit()]
    odd = digits[-1::-2]
    even = [sum(divmod(2 * d, 10)) for d in digits[-2::-2]]
    return (sum(odd) + sum(even)) % 10 == 0


def holds_secret(text: str) -> bool:
    """True when `add` refuses the text as a password, card number, key or code: a keyword value, a digit run
    that passes the Luhn check, or a vendor token the commit gate's secret patterns match."""
    from lib import cmd_status  # local: cmd_status imports this module
    return bool(_KEYWORD.search(text) or any(_luhn(m.group()) for m in _DIGITS.finditer(text))
                or any(shape.search(text) for shape in cmd_status.secret_shapes()))


def add(session: str, step: str, command: str = "", error: str = "", tab: str = "", after: str = "", check: str = "",
        extra: dict | None = None, key: str = "") -> dict | None:
    """Queue one step. Refused unless it carries the command tried and its error, is a decision, or is prepared to its final screen
    (a tab, and what happens after submit)."""
    if not session.strip() or not step.strip():
        raise ValueError("a step needs the session and the step text")
    if any(holds_secret(v) for v in (step, command, error, tab, after, check)):
        raise ValueError("a step never holds a password, card number, key or code")
    if bool(tab.strip()) != bool(after.strip()):
        raise ValueError("a prepared step carries its tab and what happens after submit together")
    if tab.strip() and (command.strip() or error.strip()):
        raise ValueError("a prepared step takes only the tab and the after-submit line")
    if not tab.strip() and bool(command.strip()) != bool(error.strip()):
        raise ValueError("a step carries the command tried and its error together")
    with failure_log.locked(path()):  # the next id and the append are one step, so two writers never share an id
        if key and any(i.get("key") == key for i in open_items()):
            return None  # one open line per key, tested under the lock so two callers never both queue it (#1901)
        nxt = max((i["id"] for i in _lines()), default=0) + 1
        item = {"id": nxt, "created": _now().isoformat(timespec="seconds"), "session": session, "step": step, "command": command, "error": error}
        if tab.strip():
            item |= {"tab": tab, "after": after, "check": check, "status": "open"}
        else:
            item |= {"status": "open", **({"key": key} if key else {}), **(extra or {})}
        _append(item)
    return item


def close(item_id: int, reason: str = "", answer: str = "") -> None:
    line = {"id": item_id, "status": "done", "closed": _now().isoformat(timespec="seconds"),
            "reason": reason, **({"answer": answer} if answer else {})}
    with failure_log.locked(path()):  # so compact never rewrites over it
        _append(line)


def close_key(key: str, reason: str) -> None:
    """Close every open line with the key once the condition behind it clears, e.g. the drain's checkout line when its check passes (#2589)."""
    for item in open_items():
        if item.get("key") == key:
            close(item["id"], reason)


def mark_gone(item_id: int) -> None:
    """Record on a closed line that its problem stopped being reported, so a return of it is queued again."""
    with failure_log.locked(path()):
        _append({"id": item_id, "gone": _now().isoformat(timespec="seconds")})


def compact() -> int:
    """Rewrite the queue with one line per id and without the rows closed over KEEP_CLOSED ago,
    and return how many lines went. The highest id stays, so the next one still counts up from it,
    and so does a maintain answer whose problem is still reported, so it is not asked again."""
    cutoff = (_now() - KEEP_CLOSED).isoformat(timespec="seconds")
    with failure_log.locked(path()):
        (lines, unread), latest = _read(), {}
        for line in lines:
            latest[line["id"]] = {**latest.get(line["id"], {}), **line}
        top = max(latest, default=0)
        kept = []
        for i, item in sorted(latest.items()):
            closed = item.get("status") in ("done", "info")
            held = item.get("answer") and not item.get("gone") and item.get("session") == "maintain"
            since = item.get("closed", item.get("created", ""))
            if i == top or held or not closed or since >= cutoff:
                kept.append(item)
        if len(kept) < len(lines):
            text = "".join(json.dumps(i) + "\n" for i in kept) + "".join(line + "\n" for line in unread)
            failure_log.write_private(path(), text)
    return len(lines) - len(kept)


def open_items() -> list[dict]:
    """The open steps the owner still has to act on."""
    return [i for i in items() if i["status"] == "open"]


def kind(item: dict) -> str:
    """The label before the first colon, e.g. "maintain branches:" is maintain-branches, and a story number in it is #N, so every story's
    "After-landing step pending for story #7:" is one kind. The owner names a kind in `done KIND` and in standing rules (#2593)."""
    return re.sub(r"#\d+", "#N", str(item.get("step", "")).split(":")[0].replace(" ", "-"))


def _show(item: dict) -> str:
    advice = f" Recommendation: {item['recommend']}" if item.get("recommend") else ""  # the question leads, then the recommendation, then the detail (#2358)
    if item.get("tab"):
        return (f"  #{item['id']} {item['step']}{advice} (prepared at {item['tab']}: you enter the secret and submit, then the agent {item['after']}"
                f"; session {item['session']}, {item['created'][:10]})")
    how = f"tried `{item['command']}`: {item['error']}" if item.get("command") else "a decision only the owner can make"
    return f"  #{item['id']} {item['step']}{advice} ({how}; session {item['session']}, {item['created'][:10]})"


def summary() -> str:
    every = items()
    open_now = open_items()
    cutoff = _now() - WEEK
    added = [i for i in every if i.get("created") and datetime.fromisoformat(i["created"]) >= cutoff]
    done = [i for i in every if i["status"] == "done" and i.get("closed", "") >= cutoff.isoformat(timespec="seconds")]
    head = f"Owner queue: {len(open_now)} open, {len(added)} added and {len(done)} done in the last seven days."
    if not open_now:
        return head + " Nothing waits on you."
    groups: dict[str, list[dict]] = {}
    for i in open_now:
        groups.setdefault(kind(i), []).append(i)
    blocks = [f"{k}: {len(v)} open. One answer closes them all: olivercode owner done {k} --answer \"WORD\"\n" + "\n".join(_show(i) for i in v)
              for k, v in groups.items()]
    return "\n".join([head, *blocks])


def command_owner(argv: list[str]) -> int:
    sub, rest = (argv[0], argv[1:]) if argv else ("", [])
    if sub == "add":
        decision = "--decision" in rest
        parsed = _flags([a for a in rest if a != "--decision"], {"--session", "--step", "--command", "--error", "--tab", "--after", "--check"})
        if parsed is None or parsed[1]:
            print(USAGE)
            return 1
        vals = parsed[0]
        prepared = bool(vals.get("--tab") or vals.get("--after"))
        if prepared and decision or (not prepared and (vals.get("--check") or decision == bool(vals.get("--command") or vals.get("--error")))):
            print("Refused: queue a step with the command tried and its error, with --decision, or with --tab, --after and an optional --check. Nothing was written.")
            return 1
        if len(vals.get("--step", "").split()) > 40:  # shortcut: only the owner's command is limited, so the longer automated lines are not refused, when to upgrade: shorten those lines to 40 words (#2358)
            print("Refused: state the step in 40 words or fewer, with the detail in a separate note. Nothing was written.")
            return 1
        try:
            item = add(vals.get("--session", ""), vals.get("--step", ""), vals.get("--command", ""), vals.get("--error", ""),
                       vals.get("--tab", ""), vals.get("--after", ""), vals.get("--check", ""))
        except ValueError as exc:
            print(f"Refused: {exc}. Nothing was written.")
            return 1
        print(f"Queued owner step #{item['id']} in {path()}")
        return 0
    if sub == "list" and not rest:
        waiting = open_items()
        print("\n".join(_show(i) for i in waiting) if waiting else "Nothing waits on the owner.")
        return 0
    if sub == "done" and (parsed := _flags(rest, {"--answer", "--always"})) and len(parsed[1]) == 1:
        target, answer = parsed[1][0], " ".join(parsed[0].get("--answer", "").split())
        if "--answer" in parsed[0] and (not answer or holds_secret(answer)):
            print("Refused: an answer holds some text and never a password, card number, key or code. Nothing was written.")
            return 1
        if target.isdigit():
            found = [i for i in open_items() if i["id"] == int(target)]
        else:  # a kind closes every open step of it with the one answer (#2009)
            found = [i for i in open_items() if kind(i) == target]
        if not found:
            print(f"No open owner step #{target}." if target.isdigit() else f"No open owner step of kind {target}.")
            return 1
        if always := parsed[0].get("--always"):  # the answer becomes a standing rule for the kind, e.g. "maintain branches:" is maintain-branches (#2008)
            from lib import local_config
            try:
                local_config.add_standing(kind(found[0]), always, _now().date().isoformat())
            except ValueError as exc:
                print(f"Refused: {exc}. Nothing was written.")
                return 1
        for item in found:
            close(item["id"], answer=answer or always or "")
            print(f"Closed owner step #{item['id']}")
            if item.get("tab"):  # what the agent does once the owner says a prepared step is done: check the result, then carry on
                check = item.get("check") or "the page in the tab or the service's API"
                print(f"Resume: check the result in {check}, then carry on with the work that waited on it: {item.get('after')}.")
            if answer:
                from lib import settle_stopped  # it imports this module
                settle_stopped.judge_answer({**item, "answer": answer})
        return 0
    if sub == "summary" and not rest:
        print(summary())
        return 0
    print(USAGE)
    return 1
