"""The fakes and the case class the heads down tests share: fake drains and a fake clock, a fake process, and the run-end and cost rows they log."""

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from _support import HomeCase, quiet, temp_dir
from lib import agent_loop, cmd_headsdown, cmd_owner, owner_queue


class FakeProcess:
    def __init__(self):
        self.pid, self.code = os.getpid(), None

    def poll(self):
        return self.code


def run_end(name, landed=0, stopped=0, carried=0, **extra):
    agent_loop.log_stage(f"run-{name}", name, "run-end", slug=f"o/{name}", landed=landed, stopped=stopped, carried=carried, **extra)


def cost_row(cost, slug="o/a", at=None, story="story-1"):
    stamp = datetime.fromtimestamp(at or time.time() + 1, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    agent_loop.append_run_log({"story": story, "round": 1, "cost_usd": cost, "at": stamp, **({"slug": slug} if slug else {})})


class FakeDrains(cmd_headsdown.Io):
    """Fake drains and a fake clock. A started drain ends at the next sleep with its repo's next (landed, stopped[, carried]) in `plan`, or (0, 0) when none is left.
    `ticks` are run one per sleep before that, and a drain a tick returns True for stays running."""

    def __init__(self, plan=None, ticks=(), stops=None):
        self.clock, self.plan, self.ticks = time.time(), plan or {}, list(ticks)
        self.drains, self.runs, self.live, self.successor, self.slept = [], [], {}, False, 0
        self.holds, self.sent = [], []  # `sent`: (repo name, drains started so far) at each send of queued board writes (#2096)
        self.flags, self.reading = [], {}  # each drain's flags after the repo, and what a fresh GitHub points reading says
        self.grooms = []  # (repo name, drains started so far) for each groom the run asks for (#1667)
        self.promoted = []  # (repo name, drains started so far) for each promote
        self.stops, self.judging, self.relaunched = stops or {}, {}, []  # each drain's stopped stories, the ones its settle judges to be left, and each relaunch (#1952)
        self.limit, self.cause, self.notices, self.stories = 99, "", [], {}  # the builder limit, why it is low, each notification, each repo's open stories
        self.restarted = []  # the record on disk at each restart of the run's process, which a fake does not replace (#3110)

    def now(self):
        return self.clock

    def tune(self, calm):
        return calm

    def builders(self):
        return self.limit

    def low_cause(self):
        return self.cause

    def busiest(self):
        return "Chrome 90%; OliverCode's own processes are not among them"

    def notify(self, text):
        self.notices.append((self.clock, text))

    def restart(self):
        self.restarted.append(cmd_headsdown.read())
        return ""

    def groom(self, repo):
        self.grooms.append((repo["name"], len(self.drains)))

    def promote(self, repo):
        self.promoted.append((repo["name"], len(self.drains)))
        return []

    def keep_awake(self, pid):
        self.holds.append(pid)
        return True

    def points(self):
        return self.reading

    def spawn(self, argv, **kwargs):
        process = FakeProcess()
        if "drain" in argv:
            name = Path(argv[argv.index("drain") + 1]).name
            self.drains.append((name, kwargs))
            self.flags.append(argv[argv.index("drain") + 2:])
            self.live[name] = process
            planned = self.stops.get(name, []).pop(0) if self.stops.get(name) else []
            stories = [s if isinstance(s, tuple) else (s, "stopped", "leave") for s in planned]  # a stop is a number, or (number, stop code, verdict[, saved files]) (#3544, #3649)
            stamp = datetime.fromtimestamp(self.clock, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            for n, code, _, *files in stories:
                agent_loop.append_run_log({"story": f"story-{n}", "repo": name, "stage": "stopped", "reason": "stopped", "code": code, "files": files[0] if files else [], "at": stamp})
            self.judging[name] = stories
        else:
            self.runs.append((argv, kwargs))
        return process

    def runner_alive(self, repo=""):
        return self.successor

    def settle(self, record, repo, may_review):
        for n, _, verdict, *_ in self.judging.pop(repo["name"], []):  # the reviewer judges each story this drain stopped
            repo.setdefault("judgements", {})[str(n)] = {"outcome": verdict, "posted": True}
        return []

    def send_cards(self, repo):
        self.sent.append((repo["name"], len(self.drains)))

    def relaunch(self, repo, numbers):
        self.relaunched.append((repo["name"], list(numbers)))

    def open_stories(self, repo):
        return self.stories.get(repo["name"], []), ""

    def sleep(self, seconds):
        self.clock += seconds
        self.slept += 1
        if self.slept > 100:
            raise AssertionError("the run never ended")
        if self.ticks and self.ticks.pop(0)(self):
            return
        for name, process in list(self.live.items()):
            planned = self.plan.get(name) or [(0, 0)]
            run_end(name, *planned.pop(0), clock=self.clock)  # `clock` keeps two rows of one second apart
            process.code = 0
            del self.live[name]

    def started(self):
        return [name for name, _ in self.drains]


class HeadsDownCase(HomeCase):
    def setUp(self):
        super().setUp()
        self.root, self.repos = temp_dir(self, resolve=True), []
        self.repos = self.add_repos("ab")

    def add_repos(self, names):
        """Make a repo for each letter of NAMES, and return every repo made so far."""
        for name in names:
            (self.root / name / "docs").mkdir(parents=True)
            (self.root / name / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "o", "repoName": name}))
            self.repos.append(str(self.root / name))
        return list(self.repos)

    def start(self, io, repos=None, **kwargs):
        return quiet(cmd_headsdown.start, repos or self.repos, io=io, **kwargs)

    def run_it(self, io, **kwargs):
        self.assertEqual(0, self.start(io, **kwargs)[0])
        quiet(cmd_headsdown.run, io)
        return cmd_headsdown.read()

    def end_time(self):
        return datetime.fromisoformat(cmd_headsdown.end_path().read_text()).timestamp()


def ask(n=7, slug="o/a", **extra):
    """A question as a run queues it."""
    return owner_queue.add("headsdown", f"Story #{n} waits on your answer (permission): May it?",
                         extra={"key": f"settle:{slug}#{n}", "story": n, **extra}, decision="permission")


def answer(item, text="Yes, allow it."):
    return quiet(cmd_owner.command_owner, ["done", str(item["id"]), "--answer", text])
