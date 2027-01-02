"""The scratch folders and config the maintain tests share."""

import contextlib
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _support import git, health_results, quiet, scratch_repo, temp_dir
from lib import health_machine, maintain, owner_queue, placement, repo_repair


_TEMPLATES = {}


def _origin_and_work_template(name, text):
    """The origin and work pair for NAME and TEXT, built once per run and copied for each case."""
    if not (_TEMPLATES.get((name, text)) or Path("/nonexistent")).exists():  # a module's cleanup may have removed it
        base = Path(tempfile.mkdtemp(prefix="oc-maintain-template-"))
        unittest.addModuleCleanup(shutil.rmtree, base, True)
        scratch_repo(base / "origin.git", bare=True, branch="main")
        work = scratch_repo(base / "work", branch="main")
        git(work, "remote", "add", "origin", str(base / "origin.git"))
        (work / name).write_text(text)
        git(work, "add", "."); git(work, "commit", "-q", "-m", "one"); git(work, "push", "-q", "origin", "main")
        _TEMPLATES[name, text] = base
    return _TEMPLATES[name, text]


class EveryStepDecides(dict):
    """A DECISION table where every maintain step names a decision, so a test of the queue's lifecycle (once, closed when gone) queues each step."""

    def __contains__(self, key):
        return True

    def get(self, key, default=None):
        return "permission"


class Base(unittest.TestCase):
    def setUp(self):
        self.home = temp_dir(self)
        self.root = temp_dir(self)
        self.claude = temp_dir(self)
        for p in (mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_FAILURE_LOG": str(self.home / "failures.log"),
                                              "OLIVERCODE_SESSIONS_DIR": str(self.home / "sessions")}),
                  mock.patch.object(maintain, "claude_dir", return_value=self.claude),
                  # so no test sweeps the real checkout
                  mock.patch.object(maintain, "OC_ROOT", temp_dir(self))):
            p.start(); self.addCleanup(p.stop)
        self.cfg = placement.Config(root=self.root, worktrees=self.root / placement.WORKTREES,
                                    archive=self.root / "_archive", watch=[], allow=[])

    def origin_and_work(self, name, text):
        """A bare origin on main and a work clone of it, in a fresh folder, with one pushed commit that writes NAME as TEXT."""
        base = temp_dir(self)
        shutil.copytree(_origin_and_work_template(name, text), base, symlinks=True, dirs_exist_ok=True)
        git(base / "work", "remote", "set-url", "origin", str(base / "origin.git"))
        return base / "origin.git", base / "work"

    @staticmethod
    def stub_checks(keep=()):
        """The patches for mock.patch.multiple: every maintain check returns nothing, except the names in `keep`."""
        return {n: mock.Mock(return_value=[]) for n in dir(maintain) if n.startswith("check_") and n not in keep}

    def daily(self, fix=True, real=(), cfg=None, with_health=True, **found):
        """A daily run and its report, on this machine's config unless `cfg` is given. Each check returns found[its name] or nothing, and one named
        in `real` runs."""
        checks = self.stub_checks(keep=tuple("check_" + r for r in real))
        for name, stub in checks.items():
            stub.return_value = found.get(name[6:], [])
        with contextlib.ExitStack() as patches:
            patches.enter_context(mock.patch.multiple(maintain, **checks))
            for target, name, value in ((repo_repair, "check", []), (placement, "config", self.cfg), (health_machine, "memory_pressure", None),
                                        (maintain.agent_loop, "append_run_log", None)):
                patches.enter_context(mock.patch.object(target, name, return_value=value))
            problems = quiet(maintain.run, fix, cfg, with_health, None, health_results)[0]
            quiet(maintain.report, problems, fix)

    def lines(self, status="open"):
        return [i["step"] for i in owner_queue.items() if i["status"] == status]
