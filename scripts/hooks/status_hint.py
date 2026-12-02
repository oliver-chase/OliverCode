#!/usr/bin/env python3
"""Claude Code UserPromptSubmit hook: a status question is answered from the status digest, with no model turn (#991, #1000).

When the owner's prompt asks what is building, what is left or when something finishes, the hook reads the board line and the open stories from
status-digest.md (cmd_status.digest_path). A message that is only a status question is blocked when the digest is fresh, and those lines are the block reason, so no model
turn runs and the message never enters the thread. A mixed message goes through with the lines added as context. Every other prompt, a prompt that
starts with "ask:", and every message from another session or a notification, gets no status lines. The hook fails open on its own error.

It numbers a new OliverCode chat (#1488): on the first prompt of an interactive session that starts in a checkout of the OliverCode repo, or that names OliverCode
when the settings name an engineBranch (#1699), it records the next thread number and gives the calls that title and pin the session. A `handoff read` prompt is
left to that command, which numbers its thread.

It sets up a session another session started (#1573): on its first prompt it gives the detach call, and in a repo with a backlog config also the repo's
next thread number with the same title and pin calls.

It also flags a long thread (#1319): when an interactive session's transcript shows 200,000 tokens of context and it has written no handoff, the next
prompt gets one line telling the session to write the handoff with `olivercode handoff write`, which prints the calls that start the next thread (#1321,
#1488), and what to do when no new session can start. The line repeats at each further 50,000 tokens (#1673): a marker in the OliverCode home's `marks` folder
holds the size at the last line. Past 250,000 each prompt the user types gets a line until another chat has read the handoff: to write it, or to start the next
chat once it is written (#1682). early-stop-guard.py holds the end of a turn past 250,000 with no handoff written. A headless builder is never flagged.
No prompt is blocked for its thread's length, and the owner is never asked to start or type a handoff (#1572).
While the user's settings hold the auto-compact window install recorded, a chat is due to be summarized, so each 200,000 here is then 300,000 and
each 250,000 is 350,000 (#1757).

It names each story the drain handed back (#1532): the owner's next prompt in an interactive OliverCode chat gets one line per open owner-queue item that
names a story, with its number, title and stop reason, and one per open slowdown bug intake queued, with its figures and proposed fix (#1695). A marker in
the same folder keeps it to once per item, and a status-only prompt that would carry such a line goes through instead of being blocked.

It warns of a costly day (#1815): the first prompt the user types after the sessions on this computer record more than the daily cap at API prices since
local midnight gets one line with the total and its chat and build parts, once a day. It stops nothing, and a status-only prompt that carries it goes through.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import failure_log  # noqa: E402
from lib import cmd_owner, cmd_status, gh_budget  # noqa: E402

STALE_SECONDS = 3600  # a digest older than this is labeled with its age
LONG_TOKENS = 200_000  # a thread past this re-reads more cached context per turn than the turn's work costs, so the handoff starts (#1319, #1682)
FORCE_TOKENS = 250_000  # past this every typed prompt gets a handoff line, and a turn that ends with no handoff written is held once (#1682)
SUMMARIZED_LONG_TOKENS = 300_000  # these two replace the two above while settings hold the auto-compact window install recorded (#1757)
SUMMARIZED_FORCE_TOKENS = 350_000
REPEAT_TOKENS = 50_000  # a flagged thread gets the line again each time its context grows this much more (#1673)
TAIL_BYTES = 1_000_000  # the last model call's usage is near the end of the transcript
STOPS_PER_PROMPT = 3  # each new story costs one title read, so the rest wait for the next prompt and the hook stays inside its timeout
SPEND_SECONDS = 0.5  # the most a prompt spends reading new transcript lines for the day's spend, so the check adds under a second (#1815)
CHARS = 1200 # the board line and the open list, about three hundred tokens, is what a status answer needs
FOLLOW = ("`olivercode watch REPO` prints each story's stage live with its time, tokens and API-price equivalent, at no model cost.\n"  # how the owner follows a run (#1518)
          "`olivercode status` shows the open count, pace and what is next, at no model cost.")
ASK_HINT = "Start your message with `ask:` to send it to the model."  # said by the answer that blocks a status question (#1747)
# A question about the board only: "status" alone, or "status" in a question or a status-of phrase. "the PR status is red" and "add a status field" are not questions.
STATUS_RE = re.compile(r"\bwhat(?:'s| is| are)\s+(?:the\s+)?status\b|\bstatus\s+(?:of|on)\b|^\s*(?:any\s+|the\s+)?status\s*\??\s*$"
                       r"|\bwhat(?:'s| is| are)\s+(?:still\s+)?(?:building|left|running|in progress|open)\b|\bhow far\b"
                       r"|\bwhen\s+(?:will|is|does)\s+(?:it|this|that|everything|the\s+\w+)\s+(?:finish|land|complete|be\s+done|be\s+ready|done|ready)\b",
                       re.IGNORECASE | re.MULTILINE)
ASK_RE = re.compile(r"\s*ask:", re.IGNORECASE)  # the owner's way to force a model turn on a status question
OC_ROOT = Path(__file__).resolve().parents[2]
NAMES_OC_RE = re.compile(r"\bolivercode\b", re.IGNORECASE)
HANDOFF_READ_RE = re.compile(r"""olivercode['"]?\s+handoff\s+read\b""", re.IGNORECASE)  # the launcher path may be quoted
# Words that may remain once the status phrase is cut out: a message that leaves any other word, such as "and fix the parser", also asks for work.
FILLER = {"a", "about", "along", "and", "any", "are", "board", "done", "far", "finish", "how", "i", "is", "it", "left", "now", "of", "on", "please",
          "queue", "ready", "right", "so", "still", "status", "that", "the", "this", "thanks", "what", "when", "whats", "will", "you", "everything"}
WORD_RE = re.compile(r"[a-z']+")


STARTED_PREFIX = "background (from the session that started this one)"  # the app opens a started session's first prompt with this
# A prompt that starts like this came from another session or the system, so the owner did not type it.
SKIP_PREFIXES = ("<cross-session-message", "[cross-session-message", "<system-notification", "[system-notification",
                 "system-notification:", "<system-reminder", "<task-notification", "<side-sessions-event", "<ci-monitor-event",
                 "[system notification", "another claude session sent a message", "<agent-message", "[subagent hand-back]",
                 "<scheduled-task", STARTED_PREFIX)


def from_owner(prompt: str) -> bool:
    """True when the owner typed the prompt: it is not a message from another session, a notification or a hand-back."""
    text = (prompt or "").lstrip().lower()
    return bool(text) and not text.startswith(SKIP_PREFIXES) and "another claude session sent a message" not in text[:300]


def is_status_question(prompt: str) -> bool:
    return from_owner(prompt) and not ASK_RE.match(prompt) and bool(STATUS_RE.search(prompt))


def is_status_only(prompt: str) -> bool:
    """True when the prompt is a status question and nothing else: every word left after the status phrase is filler."""
    if not is_status_question(prompt):
        return False
    return all(word in FILLER for word in WORD_RE.findall(STATUS_RE.sub(" ", prompt).lower()))


def open_part(text: str) -> str:
    """The digest from its title through the open stories, before the landed section, at most CHARS characters."""
    head, _, _ = text.partition("\n## Landed")
    return head.strip()[:CHARS]


def age_note(path: Path, now: float | None = None) -> str:
    """'' for a digest written within the hour, else how old it is and that `olivercode status` gives the current figures (#1313)."""
    try:
        age = (now or time.time()) - path.stat().st_mtime
    except OSError:
        return ""
    if age <= STALE_SECONDS:
        return ""
    hours = int(age // 3600)
    old = f"{hours // 24} days" if hours >= 48 else f"{hours} hours"
    return f"This digest is {old} old. Run `olivercode status` for the current figures.\n"


def digest_is_current(data: dict) -> bool:
    """Whether the digest exists, is fresh and names the Board of the repo the session runs in, so a block never answers from another repo's digest or none."""
    path = cmd_status.digest_path()
    try:
        board = re.search(r"^Board: [\w.-]+/([\w.-]+):", path.read_text(encoding="utf-8"), re.MULTILINE)
    except OSError:
        return False
    return bool(board) and not age_note(path) and board[1] == repo_name(str(data.get("cwd") or ""))


def context(prompt: str, path: Path | None = None) -> str:
    """The digest's board and open lines for a status question, or '' for any other prompt."""
    if not is_status_question(prompt):
        return ""
    path = path or cmd_status.digest_path()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return f"No status digest is written yet at {path}. Say so and offer to write it with `olivercode status digest`."
    stale = age_note(path)
    if stale:  # a stale digest gives no figures, so none can be recalled (#1329)
        return f"The status digest at {path} is stale, so none of its figures are given. {stale}Run `olivercode status` before answering."
    written = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(path.stat().st_mtime))
    return (f"Status from the status file {path}, written {written}:\n{open_part(text)}\n"
            f"Confirm any figure your answer gives with a command before stating it. The full status file is {path}, and the owner can read it there.\n"
            f"End your answer with these two lines:\n{FOLLOW}")


def context_tokens(transcript: Path) -> int:
    """The context size at the transcript's last model call: its input, cache-read and cache-write tokens, or 0 when none can be read (#1319)."""
    try:
        with transcript.open("rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - TAIL_BYTES))  # shortcut: reads only the tail, so a final record over TAIL_BYTES reads as 0; upgrade if usage lines grow that large
            lines = handle.read().decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return 0
    for line in reversed(lines):
        try:
            usage = json.loads(line).get("message", {}).get("usage")
        except (json.JSONDecodeError, AttributeError):
            continue
        if isinstance(usage, dict):
            return sum(int(usage.get(key) or 0) for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    return 0


def interactive_session(data: dict) -> str:
    """The session's id, or '' for a headless builder or input with no id."""
    if os.environ.get("OLIVERCODE_HEADLESS") == "1":  # model.HEADLESS_ENV
        return ""
    return re.sub(r"[^\w-]", "", str(data.get("session_id") or ""))


def mark_path(name: str) -> Path:
    """Where a marker goes: the `marks` folder, made when missing, so all markers together add one entry to the OliverCode home (#1726)."""
    folder = failure_log.home() / "marks"
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder / name


def rev_parse(folder: str, what: str) -> str:
    """The absolute path `git rev-parse` gives for `what` in `folder`, or '' outside a repo."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}  # an inherited GIT_DIR would answer for every folder
    done = subprocess.run(["git", "-C", folder, "rev-parse", "--path-format=absolute", what], env=env,
                          capture_output=True, text=True, timeout=3)
    return done.stdout.strip() if done.returncode == 0 else ""


def in_olivercode(folder: str) -> bool:
    """Whether `folder` is in any checkout of the repo this hook runs from, which may itself be a worktree."""
    shared = "--git-common-dir"  # the .git folder a checkout shares with its worktrees
    found = rev_parse(folder, shared) if folder else ""
    return bool(found) and found == rev_parse(str(OC_ROOT), shared)


def repo_name(folder: str) -> str:
    """The repoName in the backlog config of the repo that holds `folder`, or '' when there is none to read."""
    root = rev_parse(folder, "--show-toplevel") if folder else ""
    if not root:
        return ""
    from lib import local_config
    try:
        return str(local_config.backlog_config(Path(root)).get("repoName") or "")
    except (OSError, ValueError):
        return ""


def started_note(folder: str, session: str) -> str:
    """The calls that detach a session another session started and, in a backlog repo, number and pin it (#1573). '' once it holds a number."""
    from lib import cmd_handoff
    project, head, steps = repo_name(folder), "Another session started this one.", []
    if project:
        number, steps = cmd_handoff.claim_thread(project, session)
        if not steps:
            return ""
        head = f"Another session started this one, {project} thread {number}."
    return "\n".join([f"{head} Make these calls before the turn's work:", cmd_handoff.DETACH_STEP, *steps])


def new_thread_note(data: dict) -> str:
    """The calls that number and pin a new OliverCode chat (#1488), or set up a started session (#1573), or ''.
    Only a first prompt counts, so a later mention never takes the pin."""
    prompt, session = str(data.get("prompt") or ""), interactive_session(data)
    started = prompt.lstrip().lower().startswith(STARTED_PREFIX)
    if not session or not (started or from_owner(prompt)) or HANDOFF_READ_RE.search(prompt):
        return ""
    if context_tokens(Path(str(data.get("transcript_path") or ""))):  # a model call is on record, so this is not the first prompt
        return ""
    folder = str(data.get("cwd") or "")
    if started:
        return started_note(folder, session)
    from lib import cmd_handoff, local_config  # imported only for a new chat, not on every prompt
    named = NAMES_OC_RE.search(prompt) and local_config.setting("engineBranch")  # a user's mention renames nothing (#1699)
    if not (named or in_olivercode(folder)):
        return ""
    number, steps = cmd_handoff.claim_thread("OliverCode", session)
    if not steps:
        return ""
    return f"This is a new OliverCode chat, thread {number}. Make these calls before the turn's work:\n" + "\n".join(steps)


def handoff_sizes() -> tuple[int, int]:
    """(long, force): the context sizes the first handoff line and the forced line come at. The summarized pair applies while the user's settings
    hold the auto-compact window install recorded (#1757)."""
    from lib import claude_settings, health_checks, local_config  # imported only for a long chat
    window = health_checks.auto_compact_record().get("window")
    try:
        settings = claude_settings._read(local_config.claude_dir() / "settings.json")
    except (OSError, ValueError):
        settings = {}
    if window is not None and settings.get(health_checks.AUTO_COMPACT_KEY) == window:
        return SUMMARIZED_LONG_TOKENS, SUMMARIZED_FORCE_TOKENS
    return LONG_TOKENS, FORCE_TOKENS


def chat_length(data: dict) -> tuple[str, int, bool | None, int, int]:
    """(session id, context size, handoff state, long, force) of an interactive chat at its long size or more, else ('', 0, None, 0, 0). The state
    is None when the chat wrote no handoff, else whether another chat read it. long and force are handoff_sizes()."""
    session = interactive_session(data)
    transcript = str(data.get("transcript_path") or "")
    size = context_tokens(Path(transcript)) if session and transcript else 0
    long, force = handoff_sizes() if size >= LONG_TOKENS else (LONG_TOKENS, FORCE_TOKENS)  # no setting is read for a short chat
    if size < long:
        return "", 0, None, 0, 0
    from lib import cmd_handoff  # imported only for a long chat
    return session, size, cmd_handoff.stored_state()["written"].get(session), long, force


def handoff_line(size: int, limit: int, tell: str = "Otherwise tell the owner in one line.") -> str:
    """The line that has a chat with no handoff written write one now. `tell` says what the owner hears about it."""
    return (f"This thread's context is {size:,} tokens, past {limit:,}, so each turn costs more than the work in it. Hand off now, "
            "without asking the owner: run `olivercode handoff write PROJECT FILE` and make the calls it prints, which start the next thread "
            "in the desktop app. Start no other session. If the app refuses to start the session or would only propose it, keep reads "
            f"narrow, carry on and ask the owner nothing. {tell} "
            "The owner is never asked to start, type or approve a handoff.")


def long_thread(data: dict) -> str:
    """The line a prompt in a long interactive chat gets, or ''. With no handoff written it is given at the long size and again at each REPEAT_TOKENS
    of growth. A prompt the user typed past the force size always gets one, until another chat has read the handoff."""
    session, size, read, long, force = chat_length(data)
    forced = size >= force and from_owner(str(data.get("prompt") or ""))
    if not session or read or (read is False and not forced):
        return ""
    if read is False:
        from lib import cmd_handoff
        return (f"This thread's context is {size:,} tokens, past {force:,}, and the next chat has not started: no other chat has read this "
                "thread's handoff. Follow the start step `olivercode handoff write` printed. Tell the user in one line that the next chat has not "
                f"started, asking them nothing. {cmd_handoff.FINAL} The owner is never asked to start, type or approve a handoff.")
    marker = mark_path(f"long-thread-{session}")
    try:
        last = int(marker.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        last = 0
    # shortcut: after a compaction the next line under the force size waits for the old size plus REPEAT_TOKENS; reset the mark if compacted chats grow unflagged
    if not forced and last >= long and size - last < REPEAT_TOKENS:  # a mark under the long size predates this limit
        return ""
    marker.write_text(str(size), encoding="utf-8")
    if forced:
        return handoff_line(size, force, "Tell the user in one line that the handoff is not written yet, asking them nothing.")
    return handoff_line(size, long)


def held_note(data: dict) -> str:
    """The line the Stop hook holds a turn with: an interactive chat at its force size or more that wrote no handoff, or ''."""
    session, size, read, _, force = chat_length(data)
    return handoff_line(size, force) if session and size >= force and read is None else ""


def handed_back(data: dict) -> list[tuple[Path, dict]]:
    """(marker, item) for each open owner-queue story or slowdown no chat has shown, or [] unless the owner typed the prompt in an interactive OliverCode
    chat (#1532, #1695)."""
    session = interactive_session(data)
    if not session or not from_owner(str(data.get("prompt") or "")):
        return []
    marked = ((mark_path(f"owner-shown-{item['id']}"), item) for item in cmd_owner.open_items() if item.get("story") or item.get("slowdown"))
    new = [(marker, item) for marker, item in marked if not marker.exists()]
    if not new or in_olivercode(str(data.get("cwd") or "")):
        return new[:STOPS_PER_PROMPT]
    from lib import cmd_handoff  # a numbered OliverCode chat counts wherever it runs
    numbered = cmd_handoff.stored(cmd_handoff.THREAD_SESSIONS).get("sessions", {}).get(session, {})
    return new[:STOPS_PER_PROMPT] if "OliverCode" in numbered else []


def story_title(item: dict) -> str:
    """The story's title, read over REST from the repo the item's key names, or '' when it cannot be read."""
    slug = re.search(r":([\w.-]+/[\w.-]+)#\d+$", str(item.get("key") or ""))
    if not slug or gh_budget.refusal("rest"):
        return ""
    try:
        done = subprocess.run(["gh", "api", f"repos/{slug[1]}/issues/{item['story']}", "--jq", ".title"], capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def stop_note(data: dict) -> str:
    """One line per newly handed-back story or slowdown, each marked shown, or ''."""
    found = [(marker, item, story_title(item) if item.get("story") else "") for marker, item in handed_back(data)]
    lines = []
    for marker, item, title in found:  # marked after every title read, so a hook cut off during a read marks nothing
        try:
            marker.touch(exist_ok=False)
        except FileExistsError:  # another chat's prompt showed it first
            continue
        if item.get("slowdown"):
            lines.append(f"Tell the user the figures and the proposed fix of this confirmed slowdown: {cmd_status._text(item.get('step'), 700)}")
            continue
        reason = str(item.get("step") or "").removeprefix(f"Story #{item['story']} waits on you: ")
        named = f'"{cmd_status._text(title)}"' if title else "(title not read)"
        lines.append(f"Tell the owner the drain handed back story #{item['story']} {named}. Stop reason: {cmd_status._text(reason, 300)}")
    return "\n".join(lines)


def spend_line(data: dict) -> str:
    """The day's one spend warning for a prompt the user typed in a chat, or '' (#1815). A headless session's prompt records it as a build's."""
    if os.environ.get("OLIVERCODE_HEADLESS") == "1":
        # shortcut: one line per headless prompt, never trimmed; trim by age if the file reaches megabytes
        failure_log.append_private(mark_path("build-sessions"), f"{data.get('session_id')}\n")  # a running build has no run-log row yet
        return ""
    day, marks = date.today(), failure_log.home() / "marks"  # read without making the folder
    shown = f"spend-shown-{day}"
    if not interactive_session(data) or not from_owner(str(data.get("prompt") or "")) or (marks / shown).exists():
        return ""
    from lib import intake, local_config, usage_sessions
    try:
        state = json.loads((marks / "spend-day.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    state, partial = usage_sessions.day_spend(state, datetime.combine(day, datetime.min.time()).timestamp(), SPEND_SECONDS)
    if state["read"]:
        failure_log.write_private(mark_path("spend-day.json"), json.dumps(state))
    total, cap = sum(state["sessions"].values()), local_config.daily_cap()
    if total <= cap:
        return ""
    try:
        builds = set((marks / "build-sessions").read_text(encoding="utf-8").split())
    except OSError:
        builds = set()
    builds |= {row.get("session") for row in intake.run_rows() if usage_sessions.runner(row) == "drain"}
    built = sum(dollars for session, dollars in state["sessions"].items() if session in builds)
    try:
        mark_path(shown).touch(exist_ok=False)
    except FileExistsError:  # another chat's prompt showed it first
        return ""
    money = cmd_status._dollar_words
    return (f"Tell the user in one line: today's total on this computer is {money(total)}{' (a partial total)' if partial else ''}, past the daily cap of "
            f"{money(cap)}. Chats and their helpers spent {money(total - built)} and builds {money(built)}. The figure is at API prices and is not a bill, "
            "and nothing is stopped.")


def block_reason(path: Path) -> str:
    """The reason shown to the owner when a status-only prompt is blocked: the digest's lines and the two commands that follow a run, or a note that none is
    written yet, then how to send the message to the model."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return f"No status digest is written yet at {path}. Write it with `olivercode status digest`. {ASK_HINT}"
    return f"Status from the status file {path}:\n{open_part(text)}\n{FOLLOW}\n{ASK_HINT}"


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    if not isinstance(data, dict):
        return 0
    prompt = str(data.get("prompt") or "")
    # A status-only prompt over a stale digest goes through to the session instead of being answered from old figures (#1329).
    # So does one with a handed-back story to name, since a block adds no line to the chat (#1532).
    status_only = is_status_only(prompt) and digest_is_current(data)
    length = long_thread(data)  # read before the block, which adds no line to the chat, so a prompt due one goes through (#1682)
    spend = spend_line(data)
    if status_only and not (length or spend) and not handed_back(data):
        # The block ends the turn, so the context beside it is never read; it keeps the #991 output shape for a status-only prompt.
        print(json.dumps({"decision": "block", "reason": block_reason(cmd_status.digest_path()),
                          "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": context(prompt)}}))
        return 0
    # stop_note comes last: it sees a chat new_thread_note just numbered, and marks nothing shown if an earlier part fails.
    text = "\n".join(part for part in (context(prompt), new_thread_note(data), length, spend, stop_note(data)) if part)
    if text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}}))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001 -- a broken check must never stop the owner's prompt
        print(f"status_hint failed open: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(0)
