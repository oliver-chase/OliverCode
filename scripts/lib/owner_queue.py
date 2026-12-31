"""The owner queue: ~/.olivercode/owner-queue.jsonl (OLIVERCODE_HOME overrides the folder), one JSON line per change, the latest line per id winning.
`add` queues only a step that names an owner decision and refuses a secret in any field, `close` appends a done line, `compact` drops long-closed rows, and cmd_owner reads and answers the queue."""

from __future__ import annotations

import functools
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lib import failure_log, local_config, saved_state

KEEP_CLOSED = timedelta(days=30)  # a closed question is dropped after this
OWNER_DECISIONS = ("release", "permission", "spending", "deleting", "public change", "account change", "outside write")  # the only decisions the queue holds


def path() -> Path:
    return failure_log.home() / "owner-queue.jsonl"


def now() -> datetime:
    return datetime.now(timezone.utc)


def _read(p: Path | None = None) -> tuple[list[dict], list[str]]:
    """The rows of the queue file (this queue's, or P), and the lines it cannot read, which stay in the file."""
    p = p or path()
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


def _lines(source: Path | None = None) -> list[dict]:
    return _read(source)[0]


def _append(item: dict) -> None:
    saved_state.append(path(), item)


_FIX = re.compile(r"Fix: `?([^`]+?)`?\.?\s*$")  # the command a step's trailing `Fix:` names


def items(source: Path | None = None) -> list[dict]:
    """The latest line per id (of this queue, or of the queue file SOURCE), in id order; a done line keeps the step, command and error of the line it closes.
    A step with no recommendation takes the command its `Fix:` names as its recommendation, so the owner and an autonomous run read the same fix."""
    latest: dict[int, dict] = {}
    for line in _lines(source):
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


@functools.cache
def raw_secret_shapes() -> list[str]:
    """The commit gate's secret patterns, read from the one file they are built from (core/hooks/secret-patterns.sh),
    in that file's own POSIX extended-regex spelling."""
    text = (local_config.OC_ROOT / "core" / "hooks" / "secret-patterns.sh").read_text(encoding="utf-8")
    block = text.partition("SECRET_PATTERNS=(\n")[2].partition("\n)\n")[0]
    return [found[1].replace("'\\''", "'") for found in re.finditer(r"^  '(.*)'(?:\s+#.*)?$", block, re.M)]


@functools.cache
def secret_shapes() -> list[re.Pattern]:
    """`raw_secret_shapes`, translated to Python's spelling and compiled."""
    return [re.compile(shape.replace("[:space:]", r"\s")) for shape in raw_secret_shapes()]


def holds_secret(text: str) -> bool:
    """True when `add` refuses the text as a password, card number, key or code: a keyword value, a digit run
    that passes the Luhn check, or a vendor token the commit gate's secret patterns match."""
    return bool(_KEYWORD.search(text) or any(_luhn(m.group()) for m in _DIGITS.finditer(text))
                or any(shape.search(text) for shape in secret_shapes()))


def add(session: str, step: str, command: str = "", error: str = "", tab: str = "", after: str = "", check: str = "",
        extra: dict | None = None, key: str = "", *, decision: str | None) -> dict | None:
    """Queue one step that names an owner decision (one of OWNER_DECISIONS), with the command tried and its error, or prepared to its final screen (a tab, and what happens after submit).
    With no decision (None) nothing is queued and the text goes to the failure log, which the run report reads; an unknown decision is refused."""
    if not session.strip() or not step.strip():
        raise ValueError("a step needs the session and the step text")
    if any(holds_secret(v) for v in (step, command, error, tab, after, check)):
        raise ValueError("a step never holds a password, card number, key or code")
    if decision is not None and decision not in OWNER_DECISIONS:
        raise ValueError(f"a decision is one of {', '.join(OWNER_DECISIONS)}")
    if decision is None:
        failure_log.record("owner-queue", f"{step} {command} {error}".strip())
        return None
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
        item = {"id": nxt, "created": now().isoformat(timespec="seconds"), "session": session, "step": step, "decision": decision, "command": command, "error": error}
        if tab.strip():
            item |= {"tab": tab, "after": after, "check": check, "status": "open"}
        else:
            item |= {"status": "open", **({"key": key} if key else {}), **(extra or {})}
        _append(item)
    return item


def close(item_id: int, reason: str = "", answer: str = "", allow_skip: dict | None = None) -> None:
    """Append the done line. `allow_skip` is {"story": N, "repo": NAME, "allow_skip": FILE}: the owner's approval of one added skip, kept with the answer."""
    line = {"id": item_id, "status": "done", "closed": now().isoformat(timespec="seconds"),
            "reason": reason, **({"answer": answer} if answer else {}), **(allow_skip or {})}
    with failure_log.locked(path()):  # so compact never rewrites over it
        _append(line)


def carry_over(source: Path) -> int:
    """Append each open item of the queue file SOURCE under a new id, once (a `carried` line names its old id and date), change no line already here, and return how many were added."""
    with failure_log.locked(path()):
        have = {i.get("carried") for i in items()}
        nxt = max((i["id"] for i in _lines()), default=0) + 1
        added = 0
        for item in items(source):
            tag = f"{item['id']}@{item.get('created', '')}"
            if item.get("status") == "open" and tag not in have:
                _append({**item, "id": nxt + added, "carried": tag})
                added += 1
    return added


def skip_allowed(story: int, repo: str) -> set[str]:
    """The files in which the owner approved one added skip for the story of that repo: the queue is shared, so story numbers repeat across repos."""
    return {i["allow_skip"] for i in items() if i["status"] == "done" and i.get("allow_skip") and i.get("story") == story and i.get("repo") == repo}


def close_key(key: str, reason: str) -> None:
    """Close every open line with the key once the condition behind it clears, e.g. the drain's checkout line when its check passes (#2589)."""
    for item in open_items():
        if item.get("key") == key:
            close(item["id"], reason)


def mark_gone(item_id: int) -> None:
    """Record on a closed line that its problem stopped being reported, so a return of it is queued again."""
    with failure_log.locked(path()):
        _append({"id": item_id, "gone": now().isoformat(timespec="seconds")})


def compact() -> int:
    """Rewrite the queue with one line per id and without the rows closed over KEEP_CLOSED ago, and return how many lines went.
    The highest id stays, so the next one still counts up from it, and so does a maintain answer whose problem is still reported, so it is not asked again."""
    cutoff = (now() - KEEP_CLOSED).isoformat(timespec="seconds")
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


def found_path() -> Path:
    return failure_log.home() / "found.jsonl"


def save_found(text: str, **who) -> int | None:
    """Append an open finding with `who` (a session, or the repo and story of a build) and return its id, or None when the same words from the same source are already listed."""
    with failure_log.locked(found_path()):  # the next id and the append are one step
        rows = items(found_path())
        if any(i.get("text") == text and all(i.get(k) == v for k, v in who.items()) for i in rows):
            return None
        nxt = max((i["id"] for i in rows), default=0) + 1
        saved_state.append(found_path(), {"id": nxt, "created": now().isoformat(timespec="seconds"), **who, "text": text, "status": "open"})
    return nxt
