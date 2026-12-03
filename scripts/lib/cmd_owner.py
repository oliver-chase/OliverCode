"""Launcher command `owner`: the one queue of steps only the owner can take (#629).

~/.olivercode/owner-queue.jsonl (OLIVERCODE_HOME overrides the folder) holds one JSON line per change:

    {"id": 1, "created": "...", "session": "SID", "step": "...", "command": "...", "error": "...", "status": "open"}

A step is queued with the command the session ran and the error it returned, marked a decision the session
could not make, or prepared to its final screen: the signed-in browser tab where only the owner's secret and submit
remain, what happens after submit and how to check the result (#635). A secret in any field is refused. `done ID` appends a line with the same id and status done, and the latest line per id wins.
With `--answer` that line keeps the owner's answer, and the story a heads down run's question is about is judged once more (#1659).
Daily maintenance closes its own lines once it no longer reports them (#1723).
`summary` prints the open steps grouped by kind, and `done KIND --answer TEXT` answers every open step of a kind at once (#2009).
Standard library only.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lib import failure_log
from lib.cli import flags as _flags

USAGE = """Usage:
  olivercode owner add --session SID --step "TEXT" (--command "CMD" --error "ERROR" | --decision)
  olivercode owner add --session SID --step "TEXT" --tab URL --after "WHAT HAPPENS AFTER SUBMIT" [--check "HOW TO VERIFY"]
  olivercode owner list
  olivercode owner done ID|KIND [--answer "TEXT"] [--always ACTION]
  olivercode owner summary"""
WEEK = timedelta(days=7)


def path() -> Path:
    return failure_log.home() / "owner-queue.jsonl"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _lines() -> list[dict]:
    p = path()
    if not p.is_file():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and isinstance(item.get("id"), int):
            out.append(item)
    return out


def _append(item: dict) -> None:
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(item) + "\n")


def items() -> list[dict]:
    """The latest line per id, in id order. A done line keeps the step, command and error of the line it closes."""
    latest: dict[int, dict] = {}
    for line in _lines():
        latest[line["id"]] = {**latest.get(line["id"], {}), **line}
    return [latest[i] for i in sorted(latest)]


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


def _secret(text: str):
    """A keyword value, or a digit run that passes the Luhn check, so a 13-digit epoch is no card."""
    return _KEYWORD.search(text) or next((m for m in _DIGITS.finditer(text) if _luhn(m.group())), None)


def holds_secret(text: str) -> bool:
    """True when `add` refuses the text as a password, card number, key or code."""
    return bool(_secret(text))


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
        raise ValueError("a prepared step is the tab and the after-submit line, not a command and error")
    if not tab.strip() and bool(command.strip()) != bool(error.strip()):
        raise ValueError("a step carries the command tried and its error together")
    with failure_log.locked(path()):  # the next id and the append are one step, so two writers never share an id
        if key and any(i["status"] == "open" and i.get("key") == key for i in items()):
            return None  # one open line per key, tested under the lock so two callers never both queue it (#1901)
        nxt = max((i["id"] for i in _lines()), default=0) + 1
        if tab.strip():
            item = {"id": nxt, "created": _now().isoformat(timespec="seconds"), "session": session, "step": step,
                    "command": "", "error": "", "tab": tab, "after": after, "check": check, "status": "open"}
        else:
            item = {"id": nxt, "created": _now().isoformat(timespec="seconds"), "session": session, "step": step,
                    "command": command, "error": error, "status": "open", **(extra or {})}
        _append(item)
    return item


def close(item_id: int, reason: str = "", answer: str = "") -> None:
    _append({"id": item_id, "status": "done", "closed": _now().isoformat(timespec="seconds"), "reason": reason, **({"answer": answer} if answer else {})})


def mark_gone(item_id: int) -> None:
    """Record on a closed line that its problem stopped being reported, so a return of it is queued again (#1723)."""
    _append({"id": item_id, "gone": _now().isoformat(timespec="seconds")})


# A repeat gate block is reported by maintain and never queued for the owner, since no owner decision settles it (#1569).
REPORT_ONLY_STEPS = ("maintain blocker:",)
REPORT_ONLY_REASON = "a repeat gate block stays in the maintenance report (#1569)"


def _retire_reason(item: dict) -> str:
    """Why an open item is closed without the owner's answer, or "" when it is still the owner's to act on."""
    step = str(item.get("step", ""))
    if step.startswith(REPORT_ONLY_STEPS):
        return REPORT_ONLY_REASON
    return ""


def open_items() -> list[dict]:
    """The open steps the owner still has to act on. An item retired by _retire_reason is left out even before retire_removed closes it."""
    return [i for i in items() if i["status"] == "open" and not _retire_reason(i)]


def retire_removed() -> int:
    """Close each open item that no longer belongs in the queue, once, with the reason it was closed. Returns how many it closed (#1569)."""
    gone = [(i, _retire_reason(i)) for i in items() if i["status"] == "open" and _retire_reason(i)]
    for item, reason in gone:
        close(item["id"], reason)
    return len(gone)


def queue_denied(session: str, key: str, step: str, command: str, error: str, resolve: dict) -> dict | None:
    """The one writer for a step the permission classifier denied (#781, #787): one open line per key, carrying the exact
    command and the `resolve` check that closes it. Returns None when the key already has an open line."""
    return add(session, step, command, error, extra={"key": key, "resolve": resolve}, key=key)


def kind(item: dict) -> str:
    """The label before the first colon, e.g. "maintain branches:" is maintain-branches. The owner names a kind in `done KIND` and in standing rules (#2008, #2009)."""
    return str(item.get("step", "")).split(":")[0].replace(" ", "-")


def _show(item: dict) -> str:
    if item.get("tab"):
        return (f"  #{item['id']} {item['step']} (prepared at {item['tab']}: you enter the secret and submit, then the agent {item['after']}"
                f"; session {item['session']}, {item['created'][:10]})")
    how = f"tried `{item['command']}`: {item['error']}" if item.get("command") else "a decision only the owner can make"
    return f"  #{item['id']} {item['step']} ({how}; session {item['session']}, {item['created'][:10]})"


def resume_steps(item: dict) -> str:
    """What the agent does once the owner says a prepared step is done: check the result, then carry on (#635)."""
    check = item.get("check") or "the page in the tab or the service's API"
    return f"Resume: check the result in {check}, then carry on with the work that waited on it: {item.get('after')}."


def summary() -> str:
    every = items()
    open_items = [i for i in every if i["status"] == "open"]
    cutoff = _now() - WEEK
    added = [i for i in every if i.get("created") and datetime.fromisoformat(i["created"]) >= cutoff]
    done = [i for i in every if i["status"] == "done" and i.get("closed", "") >= cutoff.isoformat(timespec="seconds")]
    head = f"Owner queue: {len(open_items)} open, {len(added)} added and {len(done)} done in the last seven days."
    if not open_items:
        return head + " Nothing waits on you."
    groups: dict[str, list[dict]] = {}
    for i in open_items:
        groups.setdefault(kind(i), []).append(i)
    # shortcut: a kind is the label before the first colon, so each story question is its own kind, when to upgrade: a queue field that names the kind.
    blocks = [f"{k}: {len(v)} open. One answer closes them all: olivercode owner done {k} --answer \"WORD\"\n" + "\n".join(_show(i) for i in v)
              for k, v in groups.items()]
    return "\n".join([head, *blocks])


def command_owner(argv: list[str]) -> int:
    sub, rest = (argv[0], argv[1:]) if argv else ("", [])
    if sub == "add":
        parsed = _flags(rest, {"--session", "--step", "--command", "--error", "--tab", "--after", "--check"}, {"--decision"})
        if parsed is None or parsed[1]:
            print(USAGE)
            return 1
        vals, _, flags = parsed
        decision = "--decision" in flags
        prepared = bool(vals.get("--tab") or vals.get("--after"))
        if prepared and decision or (not prepared and decision == bool(vals.get("--command") or vals.get("--error"))):
            print("Refused: queue a step with the command tried and its error, with --decision, or with --tab and --after. Nothing was written.")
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
        open_items = [i for i in items() if i["status"] == "open"]
        print("\n".join(_show(i) for i in open_items) if open_items else "Nothing waits on the owner.")
        return 0
    if sub == "done" and (parsed := _flags(rest, {"--answer", "--always"})) and len(parsed[1]) == 1:
        target, answer = parsed[1][0], " ".join(parsed[0].get("--answer", "").split())
        if "--answer" in parsed[0] and (not answer or holds_secret(answer)):
            print("Refused: an answer holds some text and never a password, card number, key or code. Nothing was written.")
            return 1
        if target.isdigit():
            found = [i for i in items() if i["id"] == int(target) and i["status"] == "open"]
        else:  # a kind closes every open step of it with the one answer (#2009)
            found = [i for i in items() if i["status"] == "open" and kind(i) == target]
        if not found:
            print(f"No open owner step #{target}." if target.isdigit() else f"No open owner step of kind {target}.")
            return 1
        if always := parsed[0].get("--always"):  # the answer becomes a standing rule for the kind, e.g. "maintain branches:" is maintain-branches (#2008)
            from lib import policy
            from lib.local_config import OC_ROOT
            try:
                policy.add_standing(OC_ROOT, kind(found[0]), always, _now().date().isoformat())
            except ValueError as exc:
                print(f"Refused: {exc}. Nothing was written.")
                return 1
        for item in found:
            close(item["id"], answer=answer or always or "")
            print(f"Closed owner step #{item['id']}")
            if item.get("tab"):
                print(resume_steps(item))
            if answer:
                from lib import settle_stopped  # it imports this module
                settle_stopped.judge_answer({**item, "answer": answer})
        return 0
    if sub == "summary" and not rest:
        print(summary())
        return 0
    print(USAGE)
    return 1
