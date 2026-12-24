"""Launcher command `owner`: the one queue of steps only the owner can take.

~/.olivercode/owner-queue.jsonl (OLIVERCODE_HOME overrides the folder) holds one JSON line per change:

    {"id": 1, "created": "...", "session": "SID", "step": "...", "command": "...", "error": "...", "status": "open"}

A step is queued under the owner decision it needs (`--decision KIND`), with the command the session ran and the error it returned if it has them, or prepared to its final screen: the signed-in browser tab where only the owner's secret and submit
remain, what happens after submit and how to check the result. A secret in any field is refused. `done ID` appends a line with the same id and status done, and the latest line per id wins.
With `--allow-skip FILE` that line also names the story and FILE, so the weakened-test gate passes one skip the story adds to FILE.
With `--answer` that line keeps the owner's answer, and the story a heads down run's question is about is judged once more.
Daily maintenance closes its own lines once it no longer reports them.
`summary` prints the open steps grouped by kind, and `done KIND --answer TEXT` answers every open step of a kind at once.
"""

from __future__ import annotations

import re
import shlex
import sys
import time
from datetime import datetime, timedelta

from lib import failure_log
from lib.cli import flags as _flags
from lib.owner_queue import OWNER_DECISIONS, add, close, holds_secret, items, now, open_items, path

USAGE = """Usage:
  olivercode owner add --session SID --step "TEXT" --decision KIND [--command "CMD" --error "ERROR"]
  olivercode owner add --session SID --step "TEXT" --decision KIND --tab URL --after "WHAT HAPPENS AFTER SUBMIT" [--check "HOW TO VERIFY"]
  (KIND is one of the owner decisions: release, permission, spending, deleting, public change, account change, outside write)
  olivercode owner list
  olivercode owner done ID|KIND [--answer "TEXT"]
  olivercode owner done ID --answer "TEXT" --allow-skip FILE   (approves one added skip in FILE for that question's story)
  olivercode owner summary"""
WEEK = timedelta(days=7)


def kind(item: dict) -> str:
    """The label before the first colon, e.g. "maintain branches:" is maintain-branches, and a story number in it is #N, so every story's
    "After-landing step pending for story #7:" is one kind. The owner names a kind in `done KIND` (#2593)."""
    return re.sub(r"#\d+", "#N", str(item.get("step", "")).split(":")[0].replace(" ", "-"))


def decision_groups(items: list[dict]) -> list[list[dict]]:
    """The items grouped by the one answer each needs: the same kind with the same recommendation is one decision, so the owner answers it
    once. With no recommendation, the item's repo and story (or its own number) is the key (#3487)."""
    groups: dict[tuple, list[dict]] = {}
    for i in items:
        key = ("answer", kind(i), str(i["recommend"])) if i.get("recommend") else \
            ("item", str(i.get("repo") or ""), str(i["story"]) if i.get("story") else f"#{i['id']}")
        groups.setdefault(key, []).append(i)
    return list(groups.values())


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
    cutoff = now() - WEEK
    added = [i for i in every if i.get("created") and datetime.fromisoformat(i["created"]) >= cutoff]
    done = [i for i in every if i["status"] == "done" and i.get("closed", "") >= cutoff.isoformat(timespec="seconds")]
    head = f"Owner queue: {len(open_now)} open, {len(added)} added and {len(done)} done in the last seven days."
    if not open_now:
        return head + " Nothing waits on you."
    groups: dict[str, list[dict]] = {}
    for i in open_now:
        groups.setdefault(kind(i), []).append(i)
    blocks = [f"{k}: {len(v)} open. One answer closes them all: olivercode owner done {shlex.quote(k)} --answer \"WORD\"\n" + "\n".join(_show(i) for i in v)
              for k, v in groups.items()]
    return "\n".join([head, *blocks])


def _owner_confirms(target: str, skip: str) -> bool:
    """True when someone at a terminal types the step's number to approve the skip. A headless run and a stdin that is no terminal
    cannot. shortcut: a program that drives a pseudo-terminal can type the number, the limit is the owner's terminal, when to upgrade: a second factor the agent cannot reach (#3456)"""
    if failure_log.headless() or not sys.stdin.isatty():
        return False
    return input(f"Approve one skip in {skip} for owner step #{target}. Type the step number to confirm: ").strip() == target


def command_owner(argv: list[str]) -> int:
    sub, rest = (argv[0], argv[1:]) if argv else ("", [])
    if sub == "add":
        parsed = _flags(rest, {"--session", "--step", "--command", "--error", "--tab", "--after", "--check", "--decision"})
        if parsed is None or parsed[1]:
            print(USAGE)
            return 1
        vals = parsed[0]
        if not vals.get("--decision"):
            print(f"Refused: name the decision with --decision, one of {', '.join(OWNER_DECISIONS)}. Nothing was written.")
            return 1
        if vals.get("--check") and not (vals.get("--tab") or vals.get("--after")):
            print("Refused: --check belongs to a step prepared with --tab and --after. Nothing was written.")
            return 1
        if len(vals.get("--step", "").split()) > 40:  # shortcut: only the owner's command is limited, so the longer automated lines are not refused, when to upgrade: shorten those lines to 40 words (#2358)
            print("Refused: state the step in 40 words or fewer, with the detail in a separate note. Nothing was written.")
            return 1
        try:
            item = add(vals.get("--session", ""), vals.get("--step", ""), vals.get("--command", ""), vals.get("--error", ""),
                       vals.get("--tab", ""), vals.get("--after", ""), vals.get("--check", ""), decision=vals["--decision"])
        except ValueError as exc:
            print(f"Refused: {exc}. Nothing was written.")
            return 1
        print(f"Queued owner step #{item['id']} in {path()}")
        return 0
    if sub == "list" and not rest:
        from lib import cmd_status  # the one line a group of decisions shows is the Needs me line's (#3487)
        blocks = ["\n".join(_show(i) for i in g) if len(g) == 1 else cmd_status.needs_list(g)[0]["line"] + "\n" + "\n".join(_show(i) for i in g)
                  for g in decision_groups(open_items())]
        print("\n".join(blocks) if blocks else "Nothing waits on the owner.")
        return 0
    if sub == "done" and (parsed := _flags(rest, {"--answer", "--allow-skip"})) and len(parsed[1]) == 1:
        target, answer = parsed[1][0], " ".join(parsed[0].get("--answer", "").split())
        if "--answer" in parsed[0] and (not answer or holds_secret(answer)):
            print("Refused: an answer holds some text and never a password, card number, key or code. Nothing was written.")
            return 1
        skip = parsed[0].get("--allow-skip", "")
        if "--allow-skip" in parsed[0] and (not skip or not target.isdigit() or not answer or not _owner_confirms(target, skip)):
            print("Refused: --allow-skip takes a file, a question's number and an answer, and the owner confirms it at a terminal. Nothing was written.")
            return 1
        if target.isdigit():
            found = [i for i in open_items() if i["id"] == int(target)]
        else:  # a kind closes every open step of it with the one answer (#2009)
            found = [i for i in open_items() if kind(i) == target]
        if not found:
            print(f"No open owner step #{target}." if target.isdigit() else f"No open owner step of kind {target}.")
            return 1
        if skip and not str(found[0].get("story", "")).isdigit():
            print(f"Refused: owner step #{target} is about no story. Nothing was written.")
            return 1
        for item in found:
            close(item["id"], answer=answer, allow_skip={"story": item["story"], "repo": item.get("repo"), "allow_skip": skip} if skip else None)
            print(f"Closed owner step #{item['id']}")
            if item.get("tab"):  # what the agent does once the owner says a prepared step is done: check the result, then carry on
                check = item.get("check") or "the page in the tab or the service's API"
                print(f"Resume: check the result in {check}, then carry on with the work that waited on it: {item.get('after')}.")
            if answer:
                from lib import cmd_headsdown, settle_stopped  # they import this module
                cmd_headsdown.active(time.time())  # a run that died is ended before its answers are judged
                settle_stopped.judge_answer({**item, "answer": answer})
        return 0
    if sub == "summary" and not rest:
        print(summary())
        return 0
    print(USAGE)
    return 1