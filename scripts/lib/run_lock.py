"""The run lock: one run per repo at a time, whichever thread or terminal starts it (#992).

`olivercode drain REPO` takes the lock before it builds. A second one that finds the lock live starts no builder: it appends its
stories to the holder's queue and says who holds the run. The record sits in `runs/OWNER__REPO.json` in the OliverCode home and holds the process, who started
it, when, what it is building, the queued stories and the time of its last heartbeat. A holder whose process is gone, or whose heartbeat is older than
STALL_MINUTES, is dead, and the next run takes the lock over. Different repos have different locks, so runs in two repos go side by side. No model call.
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from lib import failure_log, gh_budget, saved_state

REPO_STOP_SECONDS = 8 * 3600

STALL_MINUTES = 30  # a lock that has not reported for this long is dead (#987 reports the same limit as a stall)
BEAT_SECONDS = 60


def path(slug: str) -> Path:
    return saved_state.path("runs/" + slug.replace("/", "__") + ".json")


@contextmanager
def _exclusive(slug: str):
    """Serialize every read-modify-write of one repo's record across processes."""
    target = path(slug)
    with failure_log.locked(target):
        yield target


def _write(target: Path, rec: dict) -> None:
    """Save the record, and remove one with nothing left in it."""
    if set(rec) - {"v"}:  # "v" is the version, not content
        saved_state.write(target, rec)
    else:
        target.unlink(missing_ok=True)


def stopped_path() -> Path:
    """The marker `olivercode stop` leaves in the OliverCode home; `olivercode resume` removes it."""
    return gh_budget.home() / "stopped"


def stopped_repos_path() -> Path:
    """The record of repos the owner stopped, as slug to the time of the stop."""
    return gh_budget.home() / "stopped-repos"


def stop_repos(slugs, now: float) -> None:
    """Record that the owner stopped each of SLUGS at NOW, dropping stops that have lapsed."""
    path = stopped_repos_path()
    with failure_log.locked(path):
        held = {k: v for k, v in saved_state.read(path).items() if isinstance(v, float) and now - v < REPO_STOP_SECONDS}
        saved_state.write(path, {**held, **dict.fromkeys(slugs, now)})


def clear_repo_stop(slug: str = "") -> bool:
    """Lift the owner's stop of SLUG, or of every repo when SLUG is empty. False when none was held."""
    path = stopped_repos_path()
    with failure_log.locked(path):
        rec = saved_state.read(path)
        if not any(isinstance(v, float) and (not slug or k == slug) for k, v in rec.items()):
            return False
        saved_state.write(path, {k: v for k, v in rec.items() if slug and k != slug and k != "v"})
    return True


def stop_refusal(*slugs: str) -> str:
    """Why no run may start now, or '' when none is stopped. With SLUGS, a repo the owner stopped within 8 hours refuses too."""
    if stopped_path().exists():
        return "Refused: this computer is stopped, so no run starts. `olivercode resume` lets runs start again."
    stopped = saved_state.read(stopped_repos_path())
    for slug in slugs:
        if isinstance(at := stopped.get(slug), float) and time.time() - at < REPO_STOP_SECONDS:
            return f"Refused: the owner stopped {slug}, so only the owner starts it again, with `olivercode resume {slug}`."
    return ""


def live_pids(now: float, alive=None) -> list[int]:
    """The process of every live run lock, and of each run still finishing after a hand over."""
    pids = []
    for record in sorted((gh_budget.home() / "runs").glob("*.json")):
        rec = saved_state.read(record)
        if not dead_reason(rec, now, alive):
            pids.append(int(rec["pid"]))
        if kept := _finishing(rec, alive):
            pids.append(int(kept["pid"]))
    return pids


def pid_alive(pid: int) -> bool:
    try:
        if int(pid or 0) <= 0:  # no pid, or 0/negative: os.kill would signal a process group, not a run (#2053)
            return False
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, OverflowError):
        return True
    return True


def dead_reason(rec: dict, now: float, alive=None) -> str:
    """Why the record's run is dead ('its process is gone', 'it has not reported for N minutes'), or '' while it is live."""
    if not rec:
        return "no run is recorded"
    if not (alive or pid_alive)(rec.get("pid", 0)):
        return f"its process {rec.get('pid')} is gone"
    quiet = now - float(rec.get("beat", 0))
    if quiet > STALL_MINUTES * 60:
        return f"it has not reported for {int(quiet // 60)} minutes"
    return ""


def locks(now: float, alive=None) -> list[tuple[str, dict, str]]:
    """Each run lock as (slug, record, why it is dead or ''). The slug comes from the file name, whose owner never holds a double underscore.
    A record with no process, such as one that only keeps a finishing run, is left out."""
    found = []
    for file in sorted((gh_budget.home() / "runs").glob("*.json")):
        rec = saved_state.read(file)
        if rec.get("pid"):
            found.append((file.stem.replace("__", "/", 1), rec, dead_reason(rec, now, alive)))
    return found


def live_locks(now: float | None = None, alive=None) -> list[tuple[str, dict]]:
    """Each live run lock as (slug, record)."""
    return [(slug, rec) for slug, rec, why in locks(time.time() if now is None else now, alive) if not why]


def mark_stopping(slug: str, pid: int) -> None:
    """Mark the run holding the lock as stopping: its drain starts no new story and ends after the work in progress."""
    with _exclusive(slug) as target:
        rec = saved_state.read(target)
        if rec.get("pid") == pid:
            _write(target, {**rec, "stopping": True})


def stopping(slug: str, pid: int) -> bool:
    """True when `mark_stopping` marked the run that holds the lock for `slug` as `pid`."""
    rec = saved_state.read(path(slug))
    return rec.get("pid") == pid and bool(rec.get("stopping"))


def active(slug: str, now: float | None = None, alive=None) -> dict:
    """The live run's record for a repo, or {} when none holds it. It reads and changes nothing."""
    rec = saved_state.read(path(slug))
    return {} if dead_reason(rec, now if now is not None else time.time(), alive) else rec


def building_elsewhere(slug: str, now: float | None = None, alive=None) -> int:
    """How many stories live runs in other repos are building, which count against the machine-wide builder limit (#1055)."""
    now = time.time() if now is None else now
    own = path(slug).name
    total = 0
    for record in path(slug).parent.glob("*.json"):
        rec = saved_state.read(record)
        if record.name != own and not dead_reason(rec, now, alive):
            total += len(rec.get("building") or [])
    return total


def wait(slug: str, pid: int, waiting: bool) -> None:
    """Record that this holder has Ready stories and no builder, or that it no longer waits, so other runs leave it a free one."""
    with _exclusive(slug) as target:
        rec = saved_state.read(target)
        if rec.get("pid") == pid and bool(rec.get("waiting")) != waiting:
            _write(target, {**{k: v for k, v in rec.items() if k != "waiting"}, **({"waiting": True} if waiting else {})})


def waiting_elsewhere(slug: str, now: float | None = None, alive=None) -> bool:
    """Whether a live run in another repo waits for a builder."""
    now = time.time() if now is None else now
    own = path(slug).name
    return any(record.name != own and (rec := saved_state.read(record)).get("waiting") and not dead_reason(rec, now, alive)
               for record in path(slug).parent.glob("*.json"))


def acquire(slug: str, who: str, now: float, want: list[int] | None = None, pid: int | None = None, alive=None) -> tuple[dict, dict, str]:
    """Take the repo's lock. Returns (held, taken, why): `held` is the live holder's record when another run holds it, and then `want` is appended to its queue
    and nothing is taken. `taken` and `why` describe a dead holder this call replaced, else ({}, ''). A live run still finishing stays on the record."""
    pid = pid or os.getpid()
    with _exclusive(slug) as target:
        rec = saved_state.read(target)
        kept = _finishing(rec, alive)
        if set(rec) - {"v"} == {"finishing"}:  # no holder, only the run still finishing
            rec = {}
        why = dead_reason(rec, now, alive)
        if rec and not why and rec.get("pid") != pid and rec.get("handing"):  # its code moved
            old = {"pid": rec.get("pid"), "building": rec.get("building") or [], "stories": rec.get("stories") or []}
            _write(target, {"pid": pid, "who": who, "since": now, "beat": now, "building": [],
                            "queue": rec.get("queue") or [], "finishing": old})
            return {}, {}, ""
        if rec and not why and rec.get("pid") != pid:
            rec["queue"] = list(rec.get("queue") or []) + [n for n in (want or []) if n not in (rec.get("queue") or [])]
            _write(target, rec)
            return rec, {}, ""
        _write(target, {"pid": pid, "who": who, "since": now, "beat": now, "building": [], "queue": [], **({"finishing": kept} if kept else {})})
        return {}, (rec if rec else {}), (why if rec else "")


def beat(slug: str, pid: int, now: float, building: list[int] | None = None) -> None:
    """Report that the holder is alive, and what it is building when `building` is given. A record another run took over is left alone."""
    with _exclusive(slug) as target:
        rec = saved_state.read(target)
        if (rec.get("finishing") or {}).get("pid") == pid and building is not None:
            rec["finishing"]["building"] = sorted(building)
            _write(target, rec)
        if rec.get("pid") != pid:
            return
        rec["beat"] = now
        if building is not None:
            rec["building"] = sorted(building)
            if building:  # a run that started a builder no longer waits
                rec.pop("waiting", None)
        _write(target, rec)


def release(slug: str, pid: int) -> list[int]:
    """Drop the lock when this process holds it. Returns the stories other runs appended since the last call, which the caller works before it leaves; the lock stays until a call finds the queue empty."""
    with _exclusive(slug) as target:
        rec = saved_state.read(target)
        if (rec.get("finishing") or {}).get("pid") == pid:  # the run that handed over has finished
            del rec["finishing"]
            _write(target, rec)
        if rec.get("pid") != pid:
            return []
        queued = list(rec.get("queue") or [])
        if queued:
            rec["queue"] = []
        else:  # a run that handed over outlasts this one, so its stories stay on record
            rec = {key: value for key, value in rec.items() if key == "finishing"}
        _write(target, rec)
        return queued


def hand_off(slug: str, pid: int, stories=()) -> None:
    """Let the next run take the lock while this one, the holder, finishes `stories`, which no other run takes until it ends."""
    with _exclusive(slug) as target:
        rec = saved_state.read(target)
        if rec.get("pid") == pid:
            _write(target, {**rec, "handing": True, "stories": sorted(stories)})


def finisher(slug: str, alive=None) -> dict:
    """The live run that handed this repo over and still finishes its stories, as
    {"pid", "building", "stories"}, else {}."""
    return _finishing(saved_state.read(path(slug)), alive)


def finishers(now: float, alive=None) -> list[tuple[str, dict]]:
    """Each (slug, finishing record) whose record has no live holder and whose finishing process is alive, read as locks reads the runs folder."""
    found = []
    for file in sorted((gh_budget.home() / "runs").glob("*.json")):
        rec = saved_state.read(file)
        if dead_reason(rec, now, alive) and (kept := _finishing(rec, alive)):
            found.append((file.stem.replace("__", "/", 1), kept))
    return found


def _finishing(rec: dict, alive=None) -> dict:
    # its process alone says it lives: it beats no time of its own, however long it waits to validate
    kept = rec.get("finishing") or {}
    return kept if kept and (alive or pid_alive)(kept.get("pid", 0)) else {}


def describe(rec: dict, now: float) -> str:
    """Who holds the run, since when and what it is building."""
    since = time.strftime("%H:%M", time.localtime(float(rec.get("since", now))))
    building = ", ".join(f"#{n}" for n in rec.get("building") or [])
    return (f"{rec.get('who', 'A run')} (process {rec.get('pid')}) holds the run since {since}, "
            f"{'building ' + building if building else 'building nothing yet'}.")


class Heartbeat:
    """A background thread that reports every BEAT_SECONDS while a run builds, since a single builder can run past the stall limit."""

    def __init__(self, slug: str, pid: int, every: float = BEAT_SECONDS, clock=time.time, also=None):
        self.slug, self.pid, self.every, self.clock, self.also = slug, pid, every, clock, also  # `also` runs on each beat, for the claims a live run keeps
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self.stop.wait(self.every):
            try:
                beat(self.slug, self.pid, self.clock())
                if self.also:
                    self.also()
            except Exception:  # noqa: BLE001 -- a thread that ends here leaves a live run to read as dead
                pass

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join(timeout=5)
