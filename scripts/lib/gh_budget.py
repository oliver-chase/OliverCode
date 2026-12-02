"""One shared GitHub rate-limit budget for every agent on this machine.

GitHub's limit belongs to the account, so several agents calling `gh` at once drain it together and
all stop at once. This module keeps the state in ~/.olivercode (outside every repo):

- gh-limit.json records when a limit was seen and the time to hold off until
- a rolling cap on writes per hour and per minute, so a burst of board writes stops before GitHub throttles it, and the
  drain is held to a share of the hourly cap, so queued board writes and the owner's sessions keep the rest. The runner's
  comments and edits, the writes of landing, bug intake and closing, and the replayed writes are recorded and never refused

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
from contextlib import contextmanager, suppress
from pathlib import Path

try:
    from lib import failure_log
    from lib.failure_log import home
except ImportError:  # loaded bare, with scripts/lib on the path
    import failure_log
    from failure_log import home

HOLD_SECONDS = 1200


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
# Set to "drain" in each process the runner starts to write to GitHub, so that process knows whose share its writes are (#1692).
LANE_ENV = "OLIVERCODE_GH_LANE"
# Every gh call, read or write, counts against a per-minute cap so parallel agents slow down together.
CALLS_PER_MINUTE = _env_int("OLIVERCODE_GH_CALLS_PER_MINUTE", 30)
# Stop before GitHub does: below this many GraphQL points every agent holds until the reset. 0 switches it off.
POINTS_FLOOR = 500  # OLIVERCODE_GH_POINTS_FLOOR overrides it, read on each call so a test or session can change it
POINTS_TTL = 60
LIMIT_TEXT = re.compile(r"rate limit (already )?exceeded|secondary rate limit|abuse detection|graphql_rate_limit", re.IGNORECASE)


def read_claims() -> dict:
    """The dispatch claims kept in the home folder, by key 'owner/repo#N', or {} when the file cannot be read."""
    try:
        return json.loads((home() / "dispatch-claims.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _state() -> dict:
    try:
        return json.loads((home() / "gh-limit.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


RESOURCES = ("rest", "graphql")


def _until(resource: str, state: dict | None = None) -> float:
    """The epoch time one resource is held until, 0 when it is free. "" asks about both, and a record with no
    resource (written before the two were tracked apart) holds both."""
    state = _state() if state is None else state
    names = RESOURCES if resource in ("", None) else (resource,)
    times = [float(state.get(n, 0)) for n in names] + [float(state.get("until", 0))]
    until = max(times)
    return until if until > time.time() else 0.0


def blocked_until(resource: str = "") -> float:
    """The epoch time calls of one resource ("rest" or "graphql", or "" for either) are held until, 0 when free."""
    return _until(resource)


def _fetch_rates() -> dict:
    """The account's REST and GraphQL budgets from `gh api rate_limit`, which costs nothing."""
    out = subprocess.run(["gh", "api", "rate_limit", "--jq",
                          ".resources|[.core.remaining,.core.reset,.graphql.remaining,.graphql.reset]|@tsv"],
                         capture_output=True, text=True, timeout=5, check=True).stdout.split()
    return {"rest": {"remaining": int(out[0]), "reset": int(out[1])}, "graphql": {"remaining": int(out[2]), "reset": int(out[3])}}


def limit_resources(command: str, output: str) -> tuple[str, ...]:
    """Which resources a limit message holds. GraphQL text holds GraphQL only, a secondary or abuse limit holds both,
    and any other limit holds what the command spends: REST for a `gh api` call, GraphQL for the rest."""
    low = output.lower()
    if "secondary rate limit" in low or "abuse detection" in low:
        return RESOURCES
    if "graphql" in low:
        return ("graphql",)
    try:
        from gh_guard import spends_points
    except ImportError:  # loaded outside the hook, where the guard is not on the path
        return ("graphql",)
    return ("graphql",) if spends_points(command) else ("rest",)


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
        state[name] = max(until, _until(name, state))
        held = max(held, state[name])
    state.pop("until", None)
    state.update({"seen": now, "by": who})
    home().mkdir(parents=True, exist_ok=True)
    with failure_log.locked(home() / "gh-limit.json"):
        # the file is read again under the lock, so a limit another agent noted meanwhile keeps its longer hold
        latest = _state()
        for name in RESOURCES:
            state[name] = max(float(state.get(name, 0)), float(latest.get(name, 0)))
        failure_log.write_private(home() / "gh-limit.json", json.dumps(state) + "\n")
    return held


def clear() -> None:
    (home() / "gh-limit.json").unlink(missing_ok=True)


def refusal(resource: str = "") -> str:
    """The text that stops a gh call, or '' when GitHub may be called. `resource` is what the call spends: "rest",
    "graphql", or "" to ask whether anything is held."""
    until = blocked_until(resource)
    if not until:
        return ""
    when = time.strftime("%H:%M", time.localtime(until))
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


@contextmanager
def _locked_queue():
    """Open the queue file for append and read under an exclusive lock, and release the lock on exit."""
    home().mkdir(parents=True, exist_ok=True)
    with open(home() / QUEUE, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield fh
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def enqueue(argv: list[str], cwd: str = "", lane: str = "") -> int:
    """Queue one gh command to run at the GraphQL reset. `lane` is the share its write counts against when it is replayed.
    Returns the queue length."""
    if not argv or os.path.basename(argv[0]) != "gh":
        raise ValueError("only gh commands are queued")
    with _locked_queue() as fh:
        fh.write(json.dumps({"id": uuid.uuid4().hex, "argv": argv, "cwd": cwd or os.getcwd(), "queued": time.time(), "lane": lane}) + "\n")
        fh.seek(0)
        return len(fh.read().splitlines())


def _parse(text: str) -> list[dict]:
    """The queued rows in file order. A row written before ids existed takes the hash of its line as its id."""
    rows = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append({**row, "id": row.get("id") or hashlib.sha1(line.encode("utf-8")).hexdigest()})
    return rows


def _read() -> list[dict]:
    try:
        return _parse((home() / QUEUE).read_text(encoding="utf-8"))
    except OSError:
        return []


def _settle(row_id: str, attempts: int | None = None) -> None:
    """Under the queue's lock, drop the row with this id, or record its failed attempts when `attempts` is given. The file is read
    again here, so a command queued while the replay runs is kept."""
    with _locked_queue() as fh:
        fh.seek(0)
        rows = _parse(fh.read())
        if attempts is None:
            rows = [r for r in rows if r["id"] != row_id]
        else:
            rows = [{**r, "attempts": attempts} if r["id"] == row_id else r for r in rows]
        fh.seek(0)
        fh.truncate()
        fh.write("".join(json.dumps(r) + "\n" for r in rows))
        fh.flush()


def _to_owner(argv: list[str], err: str) -> bool:
    """Put a write that keeps failing in the owner queue with the command and its error. False when the owner queue refuses the
    text, which leaves the write queued."""
    try:
        from lib import cmd_owner
        cmd_owner.add("gh-replay", f"a queued GitHub write failed {OWNER_AFTER} times and was not sent: run it by hand or drop it",
                      command=" ".join(argv)[:200], error=err[:200] or "no output")
    except (ImportError, ValueError):  # ImportError: loaded bare, where the owner queue is not on the path
        return False
    return True


def _run_gh(argv: list[str], cwd: str) -> subprocess.CompletedProcess:
    return subprocess.run(argv, cwd=cwd if os.path.isdir(cwd) else None, capture_output=True, text=True, timeout=120)


def sends_a_write(argv: list[str]) -> bool:
    """True when a gh command changes GitHub, by the rule the guard counts a session's writes with."""
    hooks = str(Path(__file__).resolve().parents[1] / "hooks")
    if hooks not in sys.path:  # the drain and the replay job load this module without the hooks on the path
        sys.path.append(hooks)
    from gh_guard import _step_writes
    return _step_writes(argv, " ".join(argv))


def replay(run=None) -> str:
    """Run the queued gh commands once GraphQL is free. A command that succeeds leaves the queue at once, so it is never sent
    twice. One refused because its card is archived can never be sent, so it leaves the queue at once as dropped (#1810). Any other
    failure stays queued and counted, and after OWNER_AFTER failures it moves to the owner queue. A rate limit stops the run and
    counts as no failure. A replay that starts while another runs is refused. Returns the report, also saved
    in ~/.olivercode/gh-queue-report.txt. While GraphQL is held nothing runs. An empty queue returns '' and makes no gh call."""
    home().mkdir(parents=True, exist_ok=True)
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
        when = time.strftime("%H:%M", time.localtime(blocked_until("graphql")))
        return f"{len(rows)} queued gh command(s) wait for the GraphQL reset at about {when}."
    run = run or _run_gh
    lines, sent, owned = [], 0, 0
    for row in rows:
        argv = row.get("argv", [])
        cmd = " ".join(argv)[:80]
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
    failure_log.write_private(home() / QUEUE_REPORT, report + "\n")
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
    home().mkdir(parents=True, exist_ok=True)
    with open(home() / name, "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            fh.seek(0)
            try:
                stamps = sorted(t for t in json.loads(fh.read() or "[]") if now - t < window)
            except ValueError:
                stamps = []
            mine = [t for t in stamps if isinstance(t, int)]
            recent = [t for t in stamps if now - t < 60]
            full = [(held[len(held) + count - most - 1] + span, len(held), kind)
                    for held, most, span, kind in ((stamps, cap, window, "cap"), (mine, share, window, "share"), (recent, burst, 60, "minute"))
                    if most and len(held) + count > most]
            if full:
                return max(full, key=lambda stop: stop[0])
            stamps += [int(now) if share else float(now)] * count
            fh.seek(0)
            fh.truncate()
            fh.write(json.dumps(stamps))
            fh.flush()
            return 0.0, 0, ""
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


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
    when = time.strftime("%H:%M", time.localtime(free_at))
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


def record_write(lane: str = "", now: float | None = None) -> None:
    """Count one GitHub write that is sent whatever the caps say, such as the comment on a landed story, so the count shows
    what GitHub receives. The "drain" lane counts it in the drain's share too. A later `reserve_write` sees it."""
    _reserve("gh-writes.json", 3600, sys.maxsize, now or time.time(), share=sys.maxsize if lane == "drain" else 0)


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
    """GraphQL points left and their reset, plus the REST (core) requests left. Reading the rate limit costs nothing."""
    out = subprocess.run(["gh", "api", "rate_limit", "--jq",
                          "[.resources.graphql.remaining,.resources.graphql.reset,.resources.core.remaining,.resources.graphql.limit]|@tsv"],
                         capture_output=True, text=True, timeout=5, check=True).stdout.split()
    return {"remaining": int(out[0]), "reset": int(out[1]), "rest": int(out[2]), "limit": int(out[3])}


def points_reading(fetch=None, now: float | None = None, fresh: bool = False) -> dict:
    """The GraphQL points and REST requests GitHub reports left, saved in ~/.olivercode/gh-points.json. A `fresh` reading asks
    `gh api rate_limit` (which costs no points) and saves the answer. Without `fresh` the saved reading is used while it is under
    POINTS_TTL old. A failed read falls back to the saved reading under that age, and with none it returns {}, so the caller
    allows the call. OLIVERCODE_GH_PROBE=0 makes no rate-limit call at all, so a test or offline run uses only the saved reading.
    Fails open."""
    now = now or time.time()
    path = home() / "gh-points.json"
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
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
        home().mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass
    return data


def points_refusal(fetch=None, now: float | None = None) -> str:
    """Stop a GraphQL call while GitHub reports the account's GraphQL points under the floor, before GitHub refuses it. Each
    call reads GitHub's own count, so agents outside this session that spend the points are seen. Fails open."""
    floor = int(os.environ.get("OLIVERCODE_GH_POINTS_FLOOR") or POINTS_FLOOR)
    if floor <= 0:
        return ""
    now = now or time.time()
    data = points_reading(fetch, now, fresh=True)
    if data.get("remaining", floor) < floor and data.get("reset", 0) > now:
        when = time.strftime("%H:%M", time.localtime(data["reset"]))
        return (f"GitHub has {data['remaining']} GraphQL points left, under the shared reserve of {floor}, so gh calls hold "
                f"until about {when}. Queue the pending work. See docs/RULES.md, Execution.")
    return ""


COST_LOG = "gh-cost.jsonl"
COST_KEEP = 86400
GRAPHQL_HOURLY = 5000
REST_HOURLY = 5000


def _read_rows(now: float, window: int) -> list[dict]:
    rows = []
    try:
        for line in (home() / COST_LOG).read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if now - row.get("t", 0) <= window:
                rows.append(row)
    except OSError:
        pass
    return rows


def _row_age(line: str, now: float) -> float:
    try:
        return now - json.loads(line).get("t", now)
    except ValueError:
        return 0


def note_before(key: str, fetch=None, now: float | None = None) -> None:
    """Remember the GraphQL points, REST requests and reset time left before a gh call, keyed by the tool call. The reading is the one the refusal
    check just saved while it is under POINTS_TTL old, so up to that many seconds of other agents' spending can be charged to this
    call. Fails open."""
    try:
        now = now or time.time()
        path = home() / "gh-pending.json"
        left = points_reading(fetch, now)
        if "remaining" not in left:  # the read failed, so there is nothing to measure this call against
            return
        with failure_log.locked(path):
            try:
                pending = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pending = {}
            pending = {k: v for k, v in pending.items() if now - v["t"] < 600}
            pending[key] = {"t": now, "remaining": left["remaining"], "rest": left.get("rest"), "reset": left.get("reset")}
            failure_log.write_private(path, json.dumps(pending))
    except Exception:  # noqa: BLE001 -- fail open
        pass


def _spends_graphql(command: str) -> bool:
    try:
        from gh_guard import spends_points
    except ImportError:  # loaded outside the hook, where the guard is not on the path: charge the drop as before
        return True
    return spends_points(command)


def note_after(key: str, session: str, command: str, fetch=None, now: float | None = None) -> None:
    """Log what a finished gh call spent: the drop in REST requests since note_before, and the drop in GraphQL points only when the
    command spends points. A REST command is charged no points, so a drain's spend in the same window is not its. GitHub answers from
    more than one counter, each with its own reset time, so a drop between readings that name different resets is not charged.
    The figures are approximate when other agents spend GraphQL points at the same moment. One line per call in
    ~/.olivercode/gh-cost.jsonl, kept for 24 hours."""
    try:
        now = now or time.time()
        path = home() / "gh-pending.json"
        with failure_log.locked(path):
            pending = json.loads(path.read_text(encoding="utf-8"))
            before = pending.pop(key)
            failure_log.write_private(path, json.dumps(pending))
        left = points_reading(fetch, now, fresh=True)
        if "remaining" not in left:
            return
        # shortcut: a call whose two readings come from different counters is uncounted, upgrade when GitHub names the counter that answers
        same = before.get("reset") == left.get("reset")
        points = max(0, before["remaining"] - left["remaining"]) if same and _spends_graphql(command) else 0
        rest = max(0, before["rest"] - left["rest"]) if same and before.get("rest") is not None and left.get("rest") is not None else 0
        row = {"t": now, "session": session, "cmd": " ".join(command.split())[:60], "points": points, "rest": rest}
        log = home() / COST_LOG
        with failure_log.locked(log):
            try:
                lines = log.read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
            if lines and _row_age(lines[0], now) > COST_KEEP + 3600:  # the oldest line is over 25 hours old, so rewrite without old ones
                lines = [json.dumps(r) for r in _read_rows(now, COST_KEEP)]
                failure_log.write_private(log, "".join(l + "\n" for l in lines))
            with log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row) + "\n")
    except Exception:  # noqa: BLE001 -- fail open
        pass


def share_refusal(session: str, now: float | None = None, fetch=None) -> str:
    """Hold a session that has spent more than its fair share of the hour's points while others are also active. Only spend since
    GitHub's hourly count last reset counts, because GitHub's count starts again at each reset."""
    floor = int(os.environ.get("OLIVERCODE_GH_POINTS_FLOOR") or POINTS_FLOOR)
    if not session or floor <= 0:
        return ""
    now = now or time.time()
    saved = points_reading(fetch, now)
    reset = saved.get("reset", 0)
    since = (reset if reset <= now else reset - 3600) if reset else 0
    rows = [r for r in _read_rows(now, 3600) if r["t"] >= since]
    sessions = {r["session"] for r in rows} | {session}
    if len(sessions) < 2:
        return ""
    share = (saved.get("limit", GRAPHQL_HOURLY) - floor) // len(sessions)
    mine = sum(r["points"] for r in rows if r["session"] == session)
    if mine <= share:
        return ""
    return (f"This session has spent {mine} GraphQL points this hour, over its share of {share} among {len(sessions)} "
            "active sessions, so it holds. See docs/RULES.md, Execution.")


def report(now: float | None = None, fetch=None) -> str:
    """GitHub's own GraphQL count and reset first, then the points and REST requests this machine's hooks saw spent in the last
    hour, each on its own line, then by session and by command."""
    now = now or time.time()
    left = points_reading(fetch, now, fresh=True)
    if "remaining" in left:
        when = time.strftime("%H:%M", time.localtime(left["reset"])) if left.get("reset") else "an unknown time"
        head = f"GitHub has {left['remaining']:,} of its {left.get('limit', GRAPHQL_HOURLY):,} GraphQL points left, and the hour resets at about {when}."
    else:
        head = "GitHub's GraphQL points could not be read just now."
    rows = _read_rows(now, 3600)
    if not rows:
        return f"{head}\nNo gh calls were costed in the last hour."
    graphql = sum(r.get("points", 0) for r in rows)
    rest = sum(r.get("rest", 0) for r in rows)
    out = [head,
           "Estimates below cover only the gh calls this machine's hooks saw, not drains, builders or other agents' calls.",
           f"{len(rows)} gh calls were costed in the last hour.",
           f"GraphQL: {graphql} of the {left.get('limit', GRAPHQL_HOURLY):,} hourly points, shared by gh project, gh issue and gh api graphql",
           f"REST: {rest} of the {REST_HOURLY:,} hourly requests, used by gh api repos/..."]
    for title, key in (("By session", "session"), ("By command", "cmd")):
        totals: dict[str, list[int]] = {}
        for r in rows:
            pair = totals.setdefault(r[key], [0, 0])
            pair[0] += r.get("points", 0)
            pair[1] += r.get("rest", 0)
        out.append(f"{title} (GraphQL points, REST requests):")
        out += [f"  {g:5d}  {q:5d}  {name[:60]}" for name, (g, q) in sorted(totals.items(), key=lambda kv: (-kv[1][0], -kv[1][1]))[:8]]
    return "\n".join(out)


def is_limit(text: str) -> bool:
    return bool(LIMIT_TEXT.search(text or ""))
