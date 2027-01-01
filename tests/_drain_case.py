"""The fake drain (FakeIo) and the helpers the drain tests share."""

import json
import os
import subprocess
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from _support import temp_dir, unseal_git
from lib import cmd_drain, drain_io, story_state


OWN = {"author_association": "OWNER"}

def issue(n, body="", labels=(), title=None, status="Ready", size="S"):
    """A story Ready on the board and sized, with a Files area of its own unless the body names one (#1014)."""
    if "Files area:" not in body:
        body = f"{body}\nFiles area: scripts/story_{n}.py".lstrip()
    return {**OWN, "number": n, "title": title or f"Story {n}", "body": body, "labels": [{"name": l} for l in labels], "comments": 0, "status": status, "size": size}

def said(*bodies, who="OWNER"):
    """Comment rows by an author of association `who`."""
    return [{"body": body, "author_association": who} for body in bodies]

def reads(*pages):
    """A runner that answers a paged comment read with `pages`, as `gh api --paginate --slurp` prints them."""
    return lambda args: subprocess.CompletedProcess(args, 0, json.dumps(list(pages)), "")

def quiet_machine(case):
    """Fake the drain's machine reads for the span of `case` and return the notify mock: pressure 1, read through _sysctl_text
    under memory_pressure, so a later _sysctl_text patch (FakeMachine's level) still wins; no restart due, since memory_report
    runs `top` on every pass; and no sign-in seal."""
    notify = case.enterContext(mock.patch.object(drain_io, "notify"))
    case.enterContext(mock.patch("lib.health_machine._sysctl_text", return_value="kern.memorystatus_vm_pressure_level: 1\n"))
    case.enterContext(mock.patch("lib.health_machine.memory_report", return_value=([], [])))
    unseal_git(case)
    return notify

class FakeIo:
    def branch(self):
        return "staging"  # an OliverCode checkout lands on staging, never main

    def __init__(self, issues, cap=2, builds=None, land_ok=True, stops=None):
        self.claimed_at, self.claim_start = {}, {}
        self.noted = {"Claim": set(), "Claim released": set()}
        self.agent, self.moved, self.released, self.already, self.kept, self.on_main = "drain", [], [], False, [], set()
        self.ghost_land = False
        self.kept_reasons = []
        self.refuse_close = ""
        self.slug, self.issues, self.cap, self.builds, self.land_ok, self.tokens = "o/r", list(issues), cap, builds or {}, land_ok, 10
        self.saved = set()  # stories whose card goes to Backlog (#1328, #1531)
        self.waiting = {}  # the landed stories the write limit holds, which drain points at its state's dict
        self.stop_rows = {}  # the stories a stop counted, which drain points at its state's record
        self.stops, self.owner = stops or {}, []  # story number -> the policy stop its builder hit; the owner-queue lines written
        self.closed, self.comments, self.started, self.claims, self.lock = [], [], [], set(), threading.Lock()
        self.active, self.peak_overlap = set(), []
        self.deps = {}  # story number -> the numbers of the stories that block it (#1064)
        self.leads = {}  # story number -> (sha, subject) of the lead commit its work landed under (#988)

    def add_files_area(self, i):
        self.asked = getattr(self, "asked", []) + [i["number"]]
        if i["number"] not in self.found:
            return False
        i["body"] += "\nFiles area: " + self.found[i["number"]]
        return True

    found = {}  # story number -> the Files area the model names for it (#1316)
    def landed_lead(self, i): return self.leads.get(i["number"])
    def newly_gated(self, issues): return []
    def staged(self): return False
    def write_refusal(self): return ""
    def stopped(self, n, stop): self.stops_logged = getattr(self, "stops_logged", []) + [(n, stop.text)]

    def blockers(self, i, still_open):
        """The blockers of a story that are still open, as GitHub's dependency link would name them."""
        return [b for b in self.deps.get(i["number"], []) if b not in self.closed]

    def list_open(self):
        return [i for i in self.issues if i["number"] not in self.closed]

    def claimed(self, i): return "claimed by b1 at 2026-01-02T03:04:05Z" if i["number"] in self.claims else ""
    last_start = float("-inf")
    def capacity(self, held):
        return self.cap.pop(0) if isinstance(self.cap, list) and len(self.cap) > 1 else (self.cap[0] if isinstance(self.cap, list) else self.cap)
    def limit(self): return 4
    def claim(self, n, size=""): self.claimed_at[n] = 1.0
    def beat(self, building): self.beats = getattr(self, "beats", []) + [list(building)]
    def worktree(self, n): return Path(f"/wt/{n}")
    repo = Path("/repo")
    def pending(self, n): return False
    no_validation = False
    red = []  # the failing line the base check returns on each call, "" once the list is spent (#1431)
    def base_failure(self, fresh=False):
        self.fresh_checks = [*getattr(self, "fresh_checks", []), fresh]
        self.base_checks = getattr(self, "base_checks", 0) + 1
        return self.red.pop(0) if self.red else ""
    fix = None  # the story the failing base's check files, once (#1787)
    def fix_story(self, line, issues):
        self.asked_fix = [*getattr(self, "asked_fix", []), line]
        filed, self.fix = self.fix, None
        if isinstance(filed, Exception):
            raise filed
        if filed:
            self.issues.append(filed)
            return filed["number"]
    ci = []  # the failed CI run each read returns, "" once the list is spent (#1482)
    def ci_failure(self): return self.ci.pop(0) if self.ci else ""
    def validation(self): return None if self.no_validation else ["bash", "scripts/validate.sh"]
    disk = []  # the free bytes each read returns, the last one from then on; with none the read fails, which counts as room (#1712)
    def free_space(self):
        return (self.disk.pop(0) if len(self.disk) > 1 else self.disk[0]) if self.disk else None
    def clear_leftovers(self):
        self.cleared = getattr(self, "cleared", 0) + 1
        return []
    moves_on_land = False  # True makes each landed story move OliverCode's head (#1480)
    def code_head(self): return f"head{len(self.on_main) if self.moves_on_land else 0}"
    clock = 0.0  # the fake time an end time is compared with (#1650)
    def now(self): return self.clock

    def build(self, i, wt, note):
        n = i["number"]
        with self.lock:
            self.started.append(n)
            self.active.add(n)
            self.peak_overlap.append(set(self.active))
        script = self.builds.get(n)
        out = script.pop(0) if script else {"done": True, "reason": "ok", "tokens": self.tokens}
        with self.lock:
            self.active.discard(n)
        return {"tokens": self.tokens, "summary": "Run output: ok", **out}

    def commits(self, wt): return getattr(self, "commit_count", 1)
    def stack(self, items):
        self.stacked = getattr(self, "stacked", []) + [[n for _, n in items]]
    def land(self, wt, n):
        if self.land_ok and not self.ghost_land:
            self.on_main.add(n)
        return self.land_ok, "RESULT pushed abc1234" if self.land_ok else "RESULT validate-failed"
    def comment(self, n, body): self.comments.append((n, body))
    def own_comments(self, n): return [{"body": b} for m, b in self.comments if m == n], getattr(self, "unread", "")
    def unmet(self, i, wt, lines=()): return "" if getattr(self, "passes", True) else "scenario 2 is unproven"
    def close_by_script(self, wt, n, why, stage="landed"):
        self.close_args = (why, stage)
        if self.refuse_close:
            return False, self.refuse_close
        self.closed.append(n)
        self.moved.append(n)
        return True, ""
    def release(self, n, to="open"): self.claimed_at.pop(n, None); self.released.append(n)
    def checkout_blocker(self): return getattr(self, "blocker", "")
    def fence_failure(self): return getattr(self, "fence", "")
    def update_checkout(self): self.updated = getattr(self, "updated", 0) + 1; return True
    def set_card(self, n, fields): self.cards = getattr(self, "cards", []) + [(n, fields)]
    def keep_open(self, n, reason, next, text, owner=None, note=""):
        self.kept.append(n)
        self.kept_reasons.append((n, text))
        if next in ("reader", "owner"):  # the real keep_open puts the card in Backlog for these
            self.saved.add(n)
        return story_state.move(story_state.Story(self, n, "building"), "stopped", "the drain", reason, next, text, note, owner)
    def save_work(self, wt, n): return self.saves.get(n, [])
    saves = {}  # story number -> the files its stopped builder's work was saved with (#1328)
    def landed(self, n): return self.already or (n in self.on_main)
    def policy_stop(self, n, wt): return self.stops.get(n)
    def read_report(self, i, wt, report): return self.verdict
    def checked(self, i, wt): return getattr(self, "passes", True)
    def file_remainder(self, n, lines): self.remainders = getattr(self, "remainders", []) + [n]
    def queue_owner(self, n, stop): self.owner.append((n, stop))


BROKEN = "FAIL: tests/test_machine.py"
END = "2026-11-29T18:00+00:00"
END_AT = datetime.fromisoformat(END).timestamp()
state = cmd_drain.new_state


class Patched(unittest.TestCase):
    def setUp(self):
        self.removed = self.enterContext(mock.patch.object(drain_io.placement, "remove_landed"))  # the fake worktrees at /wt/N are no folders, and a real git call slows the threads
        self.notify = quiet_machine(self)
        self.enterContext(mock.patch.object(story_state.owner_queue, "open_items", return_value=[]))  # a closed story reads the owner list: not the real one, and no read to slow the builder threads

    def with_real_blockers(self, io, linked=()):
        """`io` answering blockers() as a real drain does, where `linked` are the open stories each dependency link read names."""
        rows = json.dumps([{"number": n, "state": "open"} for n in linked])
        io.blockers = drain_io.Io(Path("/repo"), "o/r", runner=lambda args: subprocess.CompletedProcess(args, 0, rows, "")).blockers
        return io


class DrainStubs(unittest.TestCase):
    """What each drain test case shares: a home of its own, the repo o/r, the notify it reads, and no end-time file."""

    def setUp(self):
        self.home = temp_dir(self)
        mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}).start()
        os.environ.pop(cmd_drain.END_ENV, None)
        mock.patch.object(cmd_drain, "resolve_repo", return_value=Path("/x/r")).start()
        mock.patch.object(cmd_drain, "slug_of", return_value="o/r").start()
        self.notify = quiet_machine(self)
        self.addCleanup(mock.patch.stopall)

    def rows(self):
        return [json.loads(l) for l in (self.home / "run-log.jsonl").read_text().splitlines()]


class FakeMachine(unittest.TestCase):
    """#1672: the builder count follows load and memory. The computer, its load, its memory pressure and the clock are faked."""

    def setUp(self):
        home = temp_dir(self)
        self.config = home / "local.json"
        self.config.write_text("{}")
        self.cores, self.gb, self.load, self.level, self.clock = 8, 8, 8.0, 1, 1000.0
        quiet_machine(self)  # its pressure is this class's level below, which is entered later and so wins
        sysconf = os.sysconf
        for patcher in (mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home), "OLIVERCODE_LOCAL_CONFIG": str(self.config)}),
                        mock.patch.object(os, "cpu_count", lambda: self.cores),
                        mock.patch.object(os, "sysconf", lambda name: {"SC_PAGE_SIZE": 2**30, "SC_PHYS_PAGES": self.gb}.get(name) or sysconf(name)),
                        mock.patch.object(os, "getloadavg", lambda: (self.load, 0.0, 0.0)),
                        mock.patch("lib.health_machine._sysctl_text", lambda: f"kern.memorystatus_vm_pressure_level: {self.level}"),
                        mock.patch.object(cmd_drain.agent_loop, "processes", lambda: []),  # no real ps run
                        mock.patch.object(cmd_drain.time, "monotonic", lambda: self.clock)):
            self.enterContext(patcher)


GONE_LINE = "Error: 'queue' is not a valid command. Guide: olivercode guide"
