"""`olivercode stop` ends every run that works without the owner and unloads the scheduled jobs; `olivercode resume` loads them again."""

from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import time

from lib import cmd_headsdown, failure_log, launchd, run_lock, saved_state

WAIT_SECONDS = 20


def _labels() -> list[str]:
    return [job.label for job in launchd.install_jobs()]


def command_stop(wait: float = WAIT_SECONDS, sleep=time.sleep, labels=None) -> int:
    """Mark the computer stopped, end each drain as Ctrl-C does (SIGTERM releases its claims), tell the heads down run to stop, unload the loaded jobs.
    A run still alive after `wait` seconds is named with its process id, and nothing is killed."""
    marker = run_lock.stopped_path()
    kept = saved_state.read(marker).get("jobs", []) if marker.exists() else []  # a second stop keeps the first one's list
    jobs = list(kept)
    if launchd.supported():
        jobs += [label for label in (labels if labels is not None else _labels()) if label not in jobs and launchd.loaded(label)]
    failure_log.write_private(marker, json.dumps({"jobs": jobs}))  # first, so nothing starts while the runs end
    for label in jobs:
        launchd.unload(label)
    now = time.time()
    if cmd_headsdown.active(now):
        with contextlib.redirect_stdout(io.StringIO()):  # the stop files only: the drains are signaled once, below
            cmd_headsdown.stop()
    pids = [pid for pid in dict.fromkeys(run_lock.live_pids(now)) if pid != os.getpid()]
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):  # a run another user owns stays alive and lands in the 'left running' report
            pass
    deadline = time.time() + wait
    while (left := [pid for pid in pids if run_lock.pid_alive(pid)]) and time.time() < deadline:
        sleep(0.5)
    print(f"Stopped. No run starts until `olivercode resume`. Runs ended: {len(pids) - len(left)}. Jobs unloaded: {len(jobs)}.")
    if left:
        print("These runs did not stop and are left running: " + ", ".join(f"process {pid}" for pid in left) + ". End one with `kill PID`.")
        return 1
    return 0


def command_resume(repo: str = "") -> int:
    """Let runs start and load the jobs `stop` unloaded. With a REPO, lift only the owner's stop of that repo."""
    marker = run_lock.stopped_path()
    if repo:
        from lib import cmd_drain, drain_io  # cmd_drain imports cmd_headsdown, so the import waits until a repo is named
        found = drain_io.resolve_repo(repo)
        if not run_lock.clear_repo_stop(cmd_drain.slug_of(found) if found else repo):
            print(f"The owner did not stop {repo}.")
            return 1
        print(f"Resumed {repo}. A run may start it.")
        return 0
    cleared = run_lock.clear_repo_stop()
    if not marker.exists():
        print("Every repo's stop is lifted." if cleared else "This computer is not stopped.")
        return 0 if cleared else 1
    jobs = saved_state.read(marker).get("jobs", [])
    failed = [label for label in jobs if not launchd.load(label)]
    marker.unlink()
    print(f"Resumed. Runs may start. Jobs loaded: {len(jobs) - len(failed)}.")
    if failed:
        print("These jobs did not load: " + ", ".join(failed) + ". Load each with its `--schedule` command (see `olivercode health`).")
        return 1
    return 0
