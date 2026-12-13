"""`olivercode stop` ends every run that works without the owner and unloads the scheduled jobs; `olivercode resume` loads them again."""

from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import time

from lib import cmd_headsdown, failure_log, launchd, run_lock

WAIT_SECONDS = 20


def _labels() -> list[str]:
    from lib.cmd_install import install_jobs
    return [job.module.LABEL for job in install_jobs()]


def command_stop(wait: float = WAIT_SECONDS, sleep=time.sleep, labels=None) -> int:
    """Mark the computer stopped, end each drain as Ctrl-C does (SIGTERM releases its claims), tell the heads down run to stop, unload the loaded jobs.
    A run still alive after `wait` seconds is named with its process id, and nothing is killed."""
    marker = run_lock.stopped_path()
    kept = failure_log.read_json(marker).get("jobs", []) if marker.exists() else []  # a second stop keeps the first one's list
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
        except ProcessLookupError:
            pass
    deadline = time.time() + wait
    while (left := [pid for pid in pids if run_lock.pid_alive(pid)]) and time.time() < deadline:
        sleep(0.5)
    print(f"Stopped. No run starts until `olivercode resume`. Runs ended: {len(pids) - len(left)}. Jobs unloaded: {len(jobs)}.")
    if left:
        print("These runs did not stop and are left running: " + ", ".join(f"process {pid}" for pid in left) + ". End one with `kill PID`.")
        return 1
    return 0


def command_resume() -> int:
    """Let runs start and load the jobs `stop` unloaded."""
    marker = run_lock.stopped_path()
    if not marker.exists():
        print("This computer is not stopped.")
        return 1
    jobs = failure_log.read_json(marker).get("jobs", [])
    failed = [label for label in jobs if not launchd.load(label)]
    marker.unlink()
    print(f"Resumed. Runs may start. Jobs loaded: {len(jobs) - len(failed)}.")
    if failed:
        print("These jobs did not load: " + ", ".join(failed) + ". Load each with its `--schedule` command (see `olivercode health`).")
        return 1
    return 0
