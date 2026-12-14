"""One shared GitHub rate-limit budget for every agent on this machine.

GitHub's limit belongs to the account, so several agents calling `gh` at once drain it together and
all stop at once. This module keeps the state in ~/.olivercode (outside every repo):

- gh-limit.json records when a limit was seen and the time to hold off until
- a rolling cap on writes per hour and per minute, so a burst of board writes stops before GitHub throttles it, and the
  drain is held to a share of the hourly cap, so queued board writes and the owner's sessions keep the rest. The runner's
  comments and edits, the writes of landing, bug intake and closing are recorded and never refused. A replayed write is counted first and held while a cap is full

`scripts/hooks/gh_guard.py` refuses a `gh` command while the limit holds, and `gh_watch.py` records a
limit any agent hits, so one agent's failure protects all the others. Standard library only.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
import uuid
from contextlib import suppress
from pathlib import Path

try:
    from lib import failure_log, saved_state
    from lib.failure_log import home
except ImportError:  # loaded bare, with scripts/lib on the path
    import failure_log
    import saved_state
    from failure_log import home

HOLD_SECONDS = 1200
GH_TIMEOUT = 120  # seconds before a gh call fails, so a hung call cannot stall an unattended run (#2435)


def _env_int(name: str, default: int) -> int:
    """A positive whole number from the environment, else the default, so a bad value never fails the import."""
    try:
        value = int(os.environ.get(name) or default)
    except ValueError:
        return default
    return value if value > 0 else default


# GitHub also throttles a steady burst of writes whatever the points left, so the machine as a whole gets a
# rolling cap on writes. GitHub documents 500 an hour, so 250 leaves room (#1685).
WRITES_PER_HOUR = _env_int("OLIVERCODE_GH_WRITES_PER_HOUR", 250)
# The most of those the drain and its headless sessions may make, never above the machine's cap (#1478, #1685).
DRAIN_WRITES_PER_HOUR = _env_int("OLIVERCODE_GH_DRAIN_WRITES_PER_HOUR", 150)
# And no more than this many writes in any 60 seconds, across every agent. GitHub documents 80 a minute (#1685).
WRITES_PER_MINUTE = _env_int("OLIVERCODE_GH_WRITES_PER_MINUTE", 30)
CLOSE_WRITES = 3  # complete_story.py's close: the evidence comment, the close and one card write that moves and archives
# Set to "drain" in each process the runner starts to write to GitHub, so that process knows whose share its writes are (#1692).
LANE_ENV = "OLIVERCODE_GH_LANE"
# Every gh call, read or write, counts against a per-minute cap so parallel agents slow down together.
CALLS_PER_MINUTE = _env_int("OLIVERCODE_GH_CALLS_PER_MINUTE", 30)
# Stop before GitHub does: below this many GraphQL points every agent holds until the reset. 0 switches it off.
POINTS_FLOOR = 500  # OLIVERCODE_GH_POINTS_FLOOR overrides it, read on each call so a test or session can change it
POINTS_TTL = 60
REREAD_SECONDS = 5  # the points check reads GitHub again past this age
LIMIT_TEXT = re.compile(
    r"rate limit (already )?exceeded|secondary rate limit|abuse detection|graphql_rate_limit|gh calls in the last minute, the cap",
    re.IGNORECASE)


def claims_path() -> Path:
    return home() / "dispatch-claims.json"


def read_claims() -> dict:
    """The dispatch claims kept in the home folder, by key 'owner/repo#N', or {} when the file cannot be read."""
    claims = saved_state.read(claims_path())
    claims.pop("v", None)
    return claims


def saved_list(path: Path, key: str) -> list:
    """The list a window file or board copy holds under KEY. A file from before the version is a bare list and reads as it is."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    return data if isinstance(data, list) else saved_state.read(path).get(key, [])


def _state() -> dict:
    return saved_state.read(saved_state.path("gh-limit.json"))


RESOURCES = ("rest", "graphql")


def _clock(epoch: float) -> str:
    return time.strftime("%H:%M", time.localtime(epoch))


def blocked_until(resource: str = "", state: dict | None = None) -> float:
    """The epoch time calls of one resource ("rest" or "graphql", or "" for either) are held until, 0 when free."""
    state = _state() if state is None else state
    names = RESOURCES if resource in ("", None) else (resource,)
    times = [float(state.get(n, 0)) for n in names]
    until = max(times)
    return until if until > time.time() else 0.0


def _guard():
    """The gh_guard module. The drain, the replay job and repo_state run as a script load this module without the hooks on the path."""
    scripts = Path(__file__).resolve().parents[1]
    for folder in (scripts / "hooks", scripts):  # the hook, and `lib` for a module run as a script from scripts/lib
        if str(folder) not in sys.path:
            sys.path.append(str(folder))
    import gh_guard
    return gh_guard


def _rate_limit(jq: str) -> list[str]:
    """The fields JQ picks from `gh api rate_limit`, which costs nothing."""
    done = run(["api", "rate_limit", "--jq", jq], lane=None, timeout=5)
    if done.returncode:
        raise RuntimeError(done.stderr.strip() or "gh api rate_limit failed")
    return done.stdout.split()


def _fetch_rates() -> dict:
    """The account's REST and GraphQL budgets."""
    got = _fetch_points()
    return {"rest": {"remaining": got["rest"], "reset": got["rest_reset"]}, "graphql": {"remaining": got["remaining"], "reset": got["reset"]}}


def limit_resources(command: str, output: str) -> tuple[str, ...]:
    """Which resources a limit message holds. GraphQL text holds GraphQL only, a secondary or abuse limit holds both,
    and any other limit holds what the command spends: REST for a `gh api` call, GraphQL for the rest."""
    low = output.lower()
    if "secondary rate limit" in low or "abuse detection" in low:
        return RESOURCES
    if "graphql" in low:
        return ("graphql",)
    return ("graphql",) if _guard().spends_points(command) else ("rest",)


def note_limit(seconds: int = HOLD_SECONDS, who: str = "", resources: tuple[str, ...] = RESOURCES, fetch=None) -> float:
    """Record that a limit was seen on the named resources. Each is held until the reset the account reports when it
    is out, else for `seconds`; a longer hold is never shortened. Returns the latest time held until."""
    now = time.time()
    state = _state()
    rates: dict = {}
    if os.environ.get("OLIVERCODE_GH_PROBE", "1") != "0":
        try:
            rates = (fetch or _fetch_rates)()
        except Exception:  # noqa: BLE001 -- fall back to the default hold
            rates = {}
    held = 0.0
    for name in resources:
        rate = rates.get(name) or {}
        reset = rate.get("reset", 0)
        until = reset if rate.get("remaining", 1) == 0 and reset > now else now + seconds
        state[name] = max(until, blocked_until(name, state))
        held = max(held, state[name])
    state.update({"seen": now, "by": who})
    with failure_log.locked(saved_state.path("gh-limit.json")):
        # the file is read again under the lock, so a limit another agent noted meanwhile keeps its longer hold
        latest = _state()
        for name in RESOURCES:
            state[name] = max(float(state.get(name, 0)), float(latest.get(name, 0)))
        saved_state.write(saved_state.path("gh-limit.json"), state)
    return held


def clear() -> None:
    (home() / "gh-limit.json").unlink(missing_ok=True)


def refusal(resource: str = "") -> str:
    """The text that stops a gh call, or '' when GitHub may be called. `resource` is what the call spends: "rest",
    "graphql", or "" to ask whether anything is held."""
    until = blocked_until(resource)
    if not until:
        return ""
    when = _clock(until)
    if resource == "graphql":
        return (f"GitHub's GraphQL rate limit is out until about {when}, and REST calls still run. Use `gh api`, or queue the call "
                "with `olivercode gh-limit queue -- gh ...`. See docs/RULES.md, Execution.")
    return (f"GitHub's rate limit was hit, and every agent on this machine shares the hold until about {when}. Queue board writes with "
            "`olivercode gh-limit queue -- gh ...`. See docs/RULES.md, Execution.")


QUEUE = "gh-queue.jsonl"
QUEUE_REPORT = "gh-queue-report.txt"
REPLAY_LOCK = "gh-replay.lock"
# A queued write that fails this many times leaves the queue for the owner queue (`olivercode owner`).
OWNER_AFTER = 3


def _queue() -> Path:
    return home() / QUEUE


def enqueue(argv: list[str], cwd: str = "", lane: str = "") -> int:
    """Queue one gh command to run at the GraphQL reset. `lane` is the share its write counts against when it is replayed.
    Returns the queue length."""
    if not argv or os.path.basename(argv[0]) != "gh":
        raise ValueError("only gh commands are queued")
    with failure_log.locked(_queue()):
        saved_state.append(_queue(), {"id": uuid.uuid4().hex, "argv": argv, "cwd": cwd or os.getcwd(), "queued": time.time(), "lane": lane})
        return len(_queue().read_text(encoding="utf-8").splitlines())


def _parse(text: str) -> tuple[list[dict], list[str]]:
    """The queued rows in file order, and the lines that cannot be read, which stay in the file. A row written before ids existed
    takes the hash of its line as its id."""
    rows, unread = [], []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        if isinstance(row, dict):
            rows.append({**row, "id": row.get("id") or hashlib.sha1(line.encode("utf-8")).hexdigest()})
        else:
            unread.append(line)
    return rows, unread


def _read() -> list[dict]:
    try:
        return _parse(_queue().read_text(encoding="utf-8"))[0]
    except OSError:
        return []


def _settle(row_id: str, attempts: int | None = None) -> None:
    """Under the queue's lock, drop the row with this id, or record its failed attempts when `attempts` is given. The file is read
    again here, so a command queued while the replay runs is kept, and so is a line that cannot be read."""
    with failure_log.locked(_queue()):
        try:
            rows, unread = _parse(_queue().read_text(encoding="utf-8"))
        except OSError:
            return
        if attempts is None:
            rows = [r for r in rows if r["id"] != row_id]
        else:
            rows = [{**r, "attempts": attempts} if r["id"] == row_id else r for r in rows]
        failure_log.write_private(_queue(), "".join(json.dumps(r) + "\n" for r in rows) + "".join(line + "\n" for line in unread))


def _to_owner(argv: list[str], err: str) -> bool:
    """Put a write that keeps failing in the owner queue with the command and its error. False when the owner queue refuses the
    text, which leaves the write queued."""
    try:
        from lib import owner_queue
        owner_queue.add("gh-replay", f"a queued GitHub write failed {OWNER_AFTER} times and was not sent: run it by hand or drop it",
                        command=" ".join(argv)[:200], error=err[:200] or "no output")
    except (ImportError, ValueError):  # ImportError: loaded bare, where the owner queue is not on the path
        return False
    return True


def _run_gh(argv: list[str], cwd: str) -> subprocess.CompletedProcess:
    return run(argv[1:], lane=None, cwd=cwd if os.path.isdir(cwd) else None)  # the replay counted the write before it sent


def run(args: list[str], lane: str | None = "", refuse: bool = False, timeout: int = GH_TIMEOUT, cwd: str | None = None,
        input: str | None = None) -> subprocess.CompletedProcess:
    """The one runner of `gh ARGS`, with `input` on its stdin. A hung call or a missing gh returns a failed CompletedProcess. With `refuse` the call is refused first
    while the GitHub hold is on for what it spends: REST for `gh api` on a REST path, else GraphQL (#1603), or while the per-minute call cap is full, and nothing is recorded.
    Else a write is recorded in `lane`, else the environment's, and never refused. A `lane` of None records nothing: the write was counted."""
    if refuse:
        if why := refusal("rest" if args[:1] == ["api"] and "graphql" not in args else "graphql") or reserve_call():
            return subprocess.CompletedProcess(args, 1, "", why)
    elif lane is not None:
        record_if_write(["gh", *args], lane)
    try:
        return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout, cwd=cwd, input=input)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 1, "", f"gh timed out after {timeout}s")
    except OSError as exc:
        return subprocess.CompletedProcess(args, 1, "", f"gh could not run: {exc}")


def sends_a_write(argv: list[str]) -> bool:
    """True when a gh command changes GitHub, by the rule the guard counts a session's writes with."""
    return _guard()._step_writes(argv, argv)


def replay(run=None) -> str:
    """Run the queued gh commands once GraphQL is free. A command that succeeds leaves the queue at once, so it is never sent
    twice. One refused because its card is archived can never be sent, so it leaves the queue at once as dropped (#1810). Any other
    failure stays queued and counted, and after OWNER_AFTER failures it moves to the owner queue. A rate limit stops the run and
    counts as no failure. A replay that starts while another runs is refused. Returns the report, also saved
    in ~/.olivercode/gh-queue-report.txt. While GraphQL is held nothing runs, and while REST is held no REST write does. An empty queue returns '' and makes no gh call."""
    with open(home() / REPLAY_LOCK, "a+", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "Another replay is already running, and it sends each queued command once."
        try:
            return _replay(run)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _replay(run) -> str:
    rows = _read()
    if not rows:
        return ""
    if blocked_until("graphql"):
        when = _clock(blocked_until("graphql"))
        return f"{len(rows)} queued gh command(s) wait for the GraphQL reset at about {when}."
    run = run or _run_gh
    lines, sent, owned = [], 0, 0
    for row in rows:
        argv = row.get("argv", [])
        cmd = " ".join(argv)[:80]
        if not _guard().spends_points(" ".join(argv)) and blocked_until("rest"):
            lines.append(f"held: {cmd} (REST is held until about {_clock(blocked_until('rest'))}, so it stays queued)")
            continue
        if sends_a_write(argv):
            why = reserve_write(lane=row.get("lane", ""))  # before the send, so a record that fails sends nothing
            if why:
                lines.append(f"held: {cmd} ({why} The next replay continues from here.)")
                break
        try:
            done = run(argv, row.get("cwd", ""))
            failed, err = done.returncode != 0, (done.stderr or done.stdout or "").strip()
        except Exception as exc:  # noqa: BLE001 -- a timeout or a missing gh is a failed write, so it stays queued
            failed, err = True, str(exc)
        if not failed:
            _settle(row["id"])
            sent += 1
            lines.append(f"wrote: {cmd}")
            continue
        if is_limit(err):
            note_limit(who="replay", resources=limit_resources(cmd, err))
            lines.append(f"held: {cmd} (GitHub's limit stopped the run, so nothing more was sent and this failure is not counted)")
            break
        if "The item is archived and cannot be updated" in err:
            _settle(row["id"])
            lines.append(f"dropped: {cmd} (its card is archived, so GitHub refuses the write)")
            continue
        attempts = row.get("attempts", 0) + 1
        if attempts >= OWNER_AFTER and _to_owner(argv, err):
            _settle(row["id"])
            owned += 1
            lines.append(f"owner: {cmd} (failed {attempts} times, so it is in the owner queue)")
        else:
            _settle(row["id"], attempts)
            lines.append(f"kept: {cmd} ({err.splitlines()[-1][:100] if err else 'failed'})")
    moved = f", {owned} moved to the owner queue" if owned else ""
    report = f"{sent} of {len(rows)} queued gh command(s) written{moved}.\n" + "\n".join(lines)
    failure_log.write_private(saved_state.path(QUEUE_REPORT), report + "\n")
    return report


def _reserve(name: str, window: int, cap: int, now: float, share: int = 0, count: int = 1,
             burst: int = 0) -> tuple[float, int, str]:
    """Record `count` calls in a rolling window shared by every agent. Returns (0, 0, "") when they may go ahead. When
    they would pass the cap it records nothing and returns the time enough old calls have left the window, the calls
    made, and "cap". A `share` marks the drain's calls, which are also stopped at that many drain calls: then the time
    and the number are the drain's, and the kind "share". A `burst` also stops the calls once that many are in the last
    60 seconds, returning "minute" and the time that minute has room. When more than one of these stops the calls, the
    one that clears last is returned, which is the first time the calls would fit. `count` is never above the cap, the
    share or the burst.
    shortcut: a drain call is saved as whole seconds and any other with a fraction, because a drain still running older
    code subtracts every entry from the time and so each must stay a number; a third lane needs tagged entries."""
    path = saved_state.path(name)
    with failure_log.locked(path):
        stamps = sorted(t for t in saved_list(path, "t") if now - t < window)
        mine = [t for t in stamps if isinstance(t, int)]
        recent = [t for t in stamps if now - t < 60]
        full = [(held[len(held) + count - most - 1] + span, len(held), kind)
                for held, most, span, kind in ((stamps, cap, window, "cap"), (mine, share, window, "share"), (recent, burst, 60, "minute"))
                if most and len(held) + count > most]
        if full:
            return max(full, key=lambda stop: stop[0])
        stamps += [int(now) if share else float(now)] * count
        saved_state.write(path, {"t": stamps})
        return 0.0, 0, ""


def reserve_write(now: float | None = None, lane: str = "", count: int = 1) -> str:
    """Count `count` GitHub writes against the rolling hourly cap and the per-minute cap shared by every agent. Returns ''
    when they may all go ahead (and records them), or the text that stops them and records none, naming when enough old
    writes fall out of the hour or the minute. The "drain" lane is also stopped at its share of the hourly cap; a
    board-queue write or an owner session names no lane."""
    share = min(DRAIN_WRITES_PER_HOUR, WRITES_PER_HOUR) if lane == "drain" else 0
    limit = min(share or WRITES_PER_HOUR, WRITES_PER_MINUTE)
    if count > limit:
        return (f"This command holds {count} GitHub writes, more than the {limit} one command may make. Send fewer writes per "
                "command. See docs/RULES.md, Execution.")
    now = now or time.time()
    free_at, made, kind = _reserve("gh-writes.json", 3600, WRITES_PER_HOUR, now, share, count, WRITES_PER_MINUTE)
    if not free_at:
        return ""
    when = _clock(free_at)
    more = "one more" if count == 1 else f"{count} more"
    if kind == "minute":
        return (f"This machine has made {made} GitHub writes in the last minute, and {more} would pass the cap of "
                f"{WRITES_PER_MINUTE} a minute under GitHub's limit. Try again in {math.ceil(free_at - now)} seconds. "
                "See docs/RULES.md, Execution.")
    if kind == "share":
        return (f"The drain has made {made} GitHub writes in the last hour, and {more} would pass its share of {share} of this "
                f"machine's {WRITES_PER_HOUR}. It may write again after about {when}. See docs/RULES.md, Execution.")
    return (f"This machine has made {made} GitHub writes in the last hour, and {more} would pass the cap of {WRITES_PER_HOUR} "
            f"under GitHub's burst limit. Write again after about {when}. See docs/RULES.md, Execution.")


def record_write(lane: str = "") -> None:
    """Count one GitHub write that is sent whatever the caps say, such as the comment on a landed story, so the count shows
    what GitHub receives. The "drain" lane counts it in the drain's share too. A later `reserve_write` sees it."""
    _reserve("gh-writes.json", 3600, sys.maxsize, time.time(), share=sys.maxsize if lane == "drain" else 0)


def record_if_write(argv: list[str], lane: str = "") -> None:
    """Record the write a gh command is about to send, in `lane` or else the lane LANE_ENV names. A read records nothing, and
    a count that cannot be saved stops no send."""
    if sends_a_write(argv):
        with suppress(OSError):
            record_write(lane or os.environ.get(LANE_ENV, ""))


def reserve_call(now: float | None = None) -> str:
    """Count one gh call of any kind against a per-minute cap shared by every agent, so a burst from several agents
    slows down before GitHub refuses it. Returns '' when the call may go ahead, or the text naming the wait."""
    now = now or time.time()
    free_at, _, _ = _reserve("gh-calls.json", 60, CALLS_PER_MINUTE, now)
    if not free_at:
        return ""
    return (f"This machine has made {CALLS_PER_MINUTE} gh calls in the last minute, the cap under GitHub's limit. "
            f"Try again in {math.ceil(free_at - now)} seconds. See docs/RULES.md, Execution.")


def _fetch_points() -> dict:
    """GraphQL points left and their reset, plus the REST (core) requests left and their reset. Reading the rate limit costs nothing."""
    out = _rate_limit(".resources|[.graphql.remaining,.graphql.reset,.core.remaining,.graphql.limit,.core.reset]|@tsv")
    return {"remaining": int(out[0]), "reset": int(out[1]), "rest": int(out[2]), "limit": int(out[3]), "rest_reset": int(out[4])}


def _floor() -> int:
    """The GraphQL points floor. OLIVERCODE_GH_POINTS_FLOOR overrides it, 0 switches it off (so
    _env_int, which treats 0 as invalid, cannot be reused here), and a value that fails to parse
    falls back to POINTS_FLOOR."""
    try:
        return int(os.environ.get("OLIVERCODE_GH_POINTS_FLOOR") or POINTS_FLOOR)
    except ValueError:
        return POINTS_FLOOR


def points_reading(fetch=None, now: float | None = None, fresh: bool = False) -> dict:
    """The GraphQL points and REST requests GitHub reports left, saved in ~/.olivercode/gh-points.json. A `fresh` reading asks
    `gh api rate_limit` (which costs no points) and saves the answer. Without `fresh` the saved reading is used while it is under
    POINTS_TTL old. A failed read falls back to the saved reading under that age, and with none it returns {}, so the caller
    allows the call. OLIVERCODE_GH_PROBE=0 makes no rate-limit call at all, so a test or offline run uses only the saved reading.
    Fails open."""
    now = now or time.time()
    path = saved_state.path("gh-points.json")
    saved = saved_state.read(path)
    recent = now - saved.get("at", 0) <= POINTS_TTL
    if os.environ.get("OLIVERCODE_GH_PROBE", "1") == "0":
        return saved if recent else {}
    if recent and not fresh:
        return saved
    try:
        data = {"at": now, **(fetch or _fetch_points)()}
    except Exception:  # noqa: BLE001 -- fail open: the last reading if it is under a minute old, else nothing to refuse on
        return saved if recent else {}
    try:
        saved_state.write(path, data)
    except OSError:
        pass
    return data


def points_refusal(fetch=None, now: float | None = None) -> str:
    """Stop a GraphQL call while GitHub reports the account's GraphQL points under the floor, before GitHub refuses it. Each
    call reads GitHub's own count, so agents outside this session that spend the points are seen. Fails open."""
    floor = _floor()
    if floor <= 0:
        return ""
    now = now or time.time()
    data = points_reading(fetch, now)  # a reading the last call saved seconds ago stands
    if now - data.get("at", 0) > REREAD_SECONDS:
        data = points_reading(fetch, now, fresh=True)
    if data.get("remaining", floor) < floor and data.get("reset", 0) > now:
        when = _clock(data["reset"])
        return (f"GitHub has {data['remaining']} GraphQL points left, under the shared reserve of {floor}, so gh calls hold "
                f"until about {when}. Queue the pending work. See docs/RULES.md, Execution.")
    return ""


def is_limit(text: str) -> bool:
    return bool(LIMIT_TEXT.search(text or ""))
