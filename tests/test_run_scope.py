"""Every build and validation runs in a temp folder of its own, removed with the processes it started (#1615)."""

import io
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, temp_dir

from lib import agent_loop, cmd_drain, cmd_land, model, process_table, run_scope  # noqa: E402
from _drain_case import FakeIo, issue  # noqa: E402

# a test that makes temp files and deletes none, then notes where its three variables pointed
LEAVES = f"""#!/usr/bin/env bash
"{sys.executable}" -c 'import tempfile; tempfile.mkdtemp(); tempfile.mkstemp()'
mkdir "$TMPDIR/shots"; printf png > "$TMPDIR/shots/a.PNG"; printf x > "$TMPDIR/notes.txt"; ln -s /etc/hosts "$TMPDIR/link.png"
mkdir "$TMPDIR/locked" && touch "$TMPDIR/locked/file" && chmod 500 "$TMPDIR/locked"
printf '%s\\n' "$TMPDIR" "$TMP" "$TEMP" > "$SEEN"
exit "$CODE"
"""
# five processes to end: the command itself, a child, one in a session of its own, one orphaned in its own session, and a system binary orphaned
# in a process group of its own
STARTS = """
import os, subprocess, sys, time
nap = [sys.executable, "-c", "import time; time.sleep(60)"]
pids = [os.getpid(), subprocess.Popen(nap).pid, subprocess.Popen(["/bin/sleep", "60"], start_new_session=True).pid]
leave = "import subprocess, sys; print(subprocess.Popen(sys.argv[1:], start_new_session=True, stdout=subprocess.DEVNULL).pid)"
pids.append(int(subprocess.check_output([sys.executable, "-c", leave, *nap])))
regroup = leave.replace("start_new_session=True", "preexec_fn=os.setpgrp").replace("import subprocess", "import os, subprocess")
pids.append(int(subprocess.check_output([sys.executable, "-c", regroup, "/bin/sleep", "60"])))
with open(os.environ["SEEN"], "w") as fh:
    fh.write("\\n".join([os.environ["TMPDIR"], *map(str, pids)]))
print("started", flush=True)
time.sleep(60)
"""
NAP = "import time; time.sleep(60)"
# a process a short-lived parent leaves in its group: parent 1, in the server's group, working outside any worktree, and no descendant of the server
LEAVE = f"import subprocess, sys; print(subprocess.Popen([sys.executable, '-c', {NAP!r}], cwd='/', stdout=subprocess.DEVNULL).pid)"
# a server that starts a child and that leftover, writes the three pids to the file it is given, then waits
SERVER = ("import os, subprocess, sys, time; "
          f"kid = subprocess.Popen([sys.executable, '-c', {NAP!r}]); "
          f"peer = subprocess.check_output([sys.executable, '-c', {LEAVE!r}]); "
          "open(sys.argv[1], 'w').write(f'{os.getpid()} {kid.pid} {int(peer)}'); time.sleep(60)")


# a foreground drain whose one builder holds a run open on a pool thread
DRAINS = f"""
import sys
from pathlib import Path
from unittest import mock
sys.path[:0] = [{str(REPO_ROOT / 'scripts')!r}, {str(REPO_ROOT / 'tests')!r}]
from lib import cmd_drain, drain_io, run_scope
from _drain_case import FakeIo, issue

class Building(FakeIo):
    def build(self, i, wt, note):
        run_scope.run(["bash", "scripts/validate.sh"])

with mock.patch.object(cmd_drain, "resolve_repo", return_value=Path.cwd()), mock.patch.object(cmd_drain, "backlog_config", return_value={{"repoOwner": "o", "repoName": "r"}}), \\
        mock.patch.object(cmd_drain.cmd_dispatch, "origin_slug", return_value="o/r"), \\
        mock.patch.object(drain_io, "notify"):
    sys.exit(cmd_drain.command_drain(["r", "--foreground"], lambda repo, slug, parallel=None: Building([issue(1)])))
"""


def alive(pid: int) -> bool:
    state = process_table.listing("-o", "state=", "-p", str(pid)).strip()
    if state:
        return not state.startswith("Z")
    try:  # a refused `ps` lists nothing, so the process itself answers
        os.kill(pid, 0)
    except OSError:
        return False
    return True


class Base(unittest.TestCase):
    def setUp(self):
        self.home = temp_dir(self)
        self.repo = temp_dir(self)
        (self.repo / "scripts").mkdir()
        self.seen = self.home / "seen"
        patcher = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "SEEN": str(self.seen), "CODE": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def script(self, text):
        (self.repo / "scripts" / "validate.sh").write_text(text)

    def stopped(self) -> None:
        """Every process STARTS made has ended and its run folder is gone."""
        folder, *pids = self.seen.read_text().split("\n")
        self.addCleanup(lambda: [os.kill(int(p), signal.SIGKILL) for p in pids if alive(int(p))])
        self.assertEqual((5, []), (len(pids), [p for p in pids if alive(int(p))]))
        self.assertFalse(os.path.exists(folder))

    def detached(self, cwd: Path, name: str) -> tuple[int, int, int]:
        """A SERVER, its child and its leftover, the server started in `cwd` by a launcher that exited, so the server has parent 1 and none of a run's
        variables; the pids are killed at cleanup."""
        out = self.home / name
        launch = "import subprocess, sys; subprocess.Popen(sys.argv[2:], cwd=sys.argv[1], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)"
        env = {k: v for k, v in os.environ.items() if k not in run_scope.VARS}
        subprocess.run([sys.executable, "-c", launch, str(cwd), sys.executable, "-c", SERVER, str(out)], env=env, check=True)
        deadline = time.monotonic() + 30
        while True:
            words = out.read_text().split() if out.exists() else []
            if len(words) == 3:
                break
            self.assertLess(time.monotonic(), deadline, "the server never started")
            time.sleep(0.05)
        pids = tuple(map(int, words))
        self.addCleanup(lambda: [os.kill(p, signal.SIGKILL) for p in pids if alive(p)])
        return pids


class TestPassingOrFailingRun(Base):
    def folder(self) -> str:
        seen = self.seen.read_text().split()
        self.assertEqual(1, len(set(seen)))
        self.assertEqual(3, len(seen))
        self.assertNotEqual(os.environ.get("TMPDIR"), seen[0])
        self.assertFalse(os.path.exists(seen[0]))
        return seen[0]

    def test_a_validation_gets_one_folder_that_is_gone_after_a_pass_and_a_failure(self):
        self.script(LEAVES)
        validators = {"drain": lambda: agent_loop.validate_code(self.repo)[0],
                      "landing": lambda: 0 if cmd_land._validates(self.repo, io.StringIO()) else 1}
        for name, validate in validators.items():
            with self.subTest(validator=name), mock.patch.object(agent_loop.validated, "record"):
                folders = []
                for code in ("0", "1"):
                    with mock.patch.dict(os.environ, {"CODE": code}):
                        self.assertEqual(int(code), validate())
                    folders.append(self.folder())
                self.assertNotEqual(*folders)
        keep = self.home / "kept"
        keep.mkdir()
        (keep / "old.png").write_bytes(b"old")
        with mock.patch.dict(os.environ, {"CODE": "0"}):
            run_scope.run(["bash", "scripts/validate.sh"], cwd=self.repo, keep=str(keep))
        self.folder()
        self.assertEqual(["shots/a.PNG"], sorted(str(p.relative_to(keep)) for p in keep.rglob("*") if p.is_file()))  # kept after the run folder is gone, an earlier image cleared, text and links left

    def test_a_build_gets_one_folder_that_is_gone_when_it_ends(self):
        fake = temp_dir(self) / "claude"
        fake.write_text(LEAVES)
        fake.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{fake.parent}{os.pathsep}{os.environ['PATH']}", "OLIVERCODE_PROJECT_SETTINGS": "0"}):
            self.assertEqual(0, model.run_cli("task", str(self.repo))["code"])
        self.folder()

    def test_a_process_left_holding_the_output_ends_with_the_run(self):
        self.script(f'"{sys.executable}" -c "import time; time.sleep(60)" &\necho $! > "$SEEN"\n')
        began = time.monotonic()
        with mock.patch.object(agent_loop.validated, "record"):
            self.assertEqual(0, agent_loop.validate_code(self.repo)[0])
        self.assertLess(time.monotonic() - began, 20)
        self.assertFalse(alive(int(self.seen.read_text())))

    def test_a_folder_that_cannot_be_removed_is_named_in_the_run_log(self):
        real = run_scope.shutil.rmtree

        def refuse(path, ignore_errors=False):
            if not ignore_errors:
                raise PermissionError("not allowed")

        with mock.patch.object(run_scope.shutil, "rmtree", refuse):
            folder = run_scope.run([sys.executable, "-c", "import os; print(os.environ['TMPDIR'])"], stdout=subprocess.PIPE, text=True).stdout.strip()
        self.addCleanup(real, folder, ignore_errors=True)
        row = agent_loop.run_log_lines()[-1]
        self.assertIn(folder, row)
        self.assertIn("not allowed", row)


class TestLeftByARunner(Base):
    """A run folder whose runner is gone is removed by the next drain, which ends the programs the folder marks first (#3238)."""

    def started(self, owner: int) -> tuple[Path, subprocess.Popen]:
        """A run folder named for `owner`, and a program that marks it, as a run's command does."""
        folder = self.home / f"{run_scope.RUN_PREFIX}{owner}-run"
        folder.mkdir()
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True, env={**os.environ, "TMPDIR": str(folder)})
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return folder, proc

    def next_drain(self) -> None:
        for path in run_scope.leftovers(str(self.home)):
            run_scope.remove(path)

    def test_a_program_and_a_detached_server_of_a_dead_runner_end_and_are_named_in_the_log_when_the_next_drain_removes_its_folder(self):
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        folder, child = self.started(gone.pid)
        worktree = self.home / "_worktrees.noindex" / "Repo-9"  # the story worktree the dead run worked in
        worktree.mkdir(parents=True)
        run_scope._record_worktree(str(folder), str(worktree))
        time.sleep(3)  # a server must start more than a second after its run
        server = self.detached(worktree, "dead")
        with mock.patch.object(run_scope, "BASE", str(self.home)):  # the run's folder is in the scanned temp folders
            self.next_drain()
        self.assertEqual([False, False, False, False], [alive(child.pid), alive(server[0]), alive(server[1]), folder.exists()])
        self.assertTrue(any(str(child.pid) in row and "sleep(60)" in row for row in agent_loop.run_log_lines()))
        self.assertTrue(any(str(server[0]) in row for row in agent_loop.run_log_lines()))

    def test_a_program_of_a_live_runner_is_left_alone_when_the_next_drain_passes_its_folder(self):
        _, child = self.started(os.getpid())
        self.next_drain()
        self.assertTrue(alive(child.pid))


class TestProgramByTempVariable(Base):
    """A command's shell replaces TMPDIR and leaves TMP naming the run folder with `/private`, so a program is the run's by any of the three (#3566)."""

    def test_a_program_whose_tmpdir_was_replaced_ends_with_the_build_and_is_named_in_the_log(self):
        starter = ("import os, subprocess, sys; env = {**os.environ, 'TMP': '/private' + os.environ['TMPDIR'], 'TMPDIR': '/elsewhere'}; "
                   "print(subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True, stdout=subprocess.DEVNULL, env=env).pid)")
        done = run_scope.run([sys.executable, "-c", starter], stdout=subprocess.PIPE, text=True)
        pid = int(done.stdout)
        self.addCleanup(lambda: alive(pid) and os.kill(pid, signal.SIGKILL))
        self.assertFalse(alive(pid))
        self.assertTrue(any(str(pid) in row for row in agent_loop.run_log_lines()))

    def test_a_program_naming_another_runs_folder_keeps_running(self):
        other = self.home / f"{run_scope.RUN_PREFIX}1-other"
        other.mkdir()
        program = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True,
                                   env={**os.environ, "TMP": f"/private{other}", "TMPDIR": "/elsewhere"})
        self.addCleanup(program.wait)
        self.addCleanup(program.kill)
        run_scope.run([sys.executable, "-c", "pass"])
        self.assertTrue(alive(program.pid))


class TestStoppedRun(Base):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(run_scope, "_stopped", False)  # stop_all refuses later runs for the life of its process
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.repo / "starts.py").write_text(STARTS)
        self.script(f'"{sys.executable}" starts.py\n')

    def test_a_validation_past_its_limit_ends_every_process_and_the_folder(self):
        def landing():
            log = io.StringIO()
            return cmd_land._validates(self.repo, log), log.getvalue()

        rows = ((agent_loop.TIMED_OUT, lambda: agent_loop.validate_code(self.repo)), (False, landing))
        for expected, validate in rows:
            with self.subTest(expected=expected), mock.patch.object(agent_loop, "VALIDATE_TIMEOUT", 4):
                outcome, text = validate()
                self.assertEqual(expected, outcome)
                self.assertIn("ran past 4 seconds and was stopped", text)
                self.stopped()

    def test_a_run_ends_its_orphans_as_it_goes_and_its_detached_servers_at_its_end_and_spares_the_rest(self):
        mine = self.home / "_worktrees.noindex" / "Repo-7"  # a story worktree, where the run and its detached servers work
        (mine / "scripts").mkdir(parents=True)
        nap = f'"{sys.executable}" -c "{NAP}"'
        (mine / "scripts" / "validate.sh").write_text(f'{nap} &\necho $! > "$SEEN.live"\n( {nap} & echo $! > "$SEEN.orphan" )\nwait\n')
        elsewhere = self.home / "elsewhere"  # outside every story worktree
        elsewhere.mkdir()
        older = self.detached(mine, "older")  # started before the run
        outside = self.detached(elsewhere, "outside")
        quiet = []
        with mock.patch.object(run_scope, "LOOK", 0.2), mock.patch.object(run_scope, "BASE", str(self.home)), \
                mock.patch.object(run_scope, "QUIET_AFTER", 1), mock.patch.object(run_scope, "QUIET_CPU", 0.3):  # run folders are in the scanned temp folders
            with mock.patch.object(run_scope, "QUIET_AFTER", 600), run_scope.popen([sys.executable, "-c", "while True: pass"], on_quiet=lambda: quiet.append("working")):
                time.sleep(2.5)  # shorter than the window, so a loaded machine's low CPU share is never judged
            with run_scope.popen(["bash", "scripts/validate.sh"], cwd=mine, on_quiet=lambda: quiet.append("idle")) as proc:
                orphan_file, live_file = (self.home / f"seen.{name}" for name in ("orphan", "live"))
                deadline = time.monotonic() + 30
                while not (orphan_file.exists() and live_file.exists() and orphan_file.read_text() and live_file.read_text()):
                    self.assertLess(time.monotonic(), deadline, "the run never started")
                    time.sleep(0.05)
                pids = int(orphan_file.read_text()), int(live_file.read_text())
                self.addCleanup(lambda: [os.kill(p, signal.SIGKILL) for p in pids if alive(p)])
                while alive(pids[0]):
                    self.assertLess(time.monotonic(), deadline, "the orphan was never ended")
                    time.sleep(0.05)
                self.assertEqual((None, True), (proc.poll(), alive(pids[1])))
                time.sleep(3)  # a server must start more than a second after its run
                server = self.detached(mine, "server")
                live_child = subprocess.Popen([sys.executable, "-c", NAP], cwd=mine)  # a child of this test, still running when the run ends
                self.addCleanup(live_child.wait)
                self.addCleanup(live_child.kill)
            self.assertEqual(["idle"], quiet)  # an idle run is called once across its windows and keeps running, a working one never
            self.assertEqual([False, False, True], [alive(p) for p in server])  # the server and its child end, its leftover in the group does not
            self.assertEqual([True] * 7, [alive(p) for p in (*older, *outside, live_child.pid)])
            self.assertTrue(any(str(server[0]) in row for row in agent_loop.run_log_lines()))

            other = self.home / f"{run_scope.RUN_PREFIX}{os.getpid()}-other"  # another live run that records the same story worktree
            other.mkdir()
            run_scope._record_worktree(str(other), str(mine))
            with run_scope.popen(["bash", "-c", "sleep 60"], cwd=mine, stdout=subprocess.DEVNULL):
                time.sleep(3)
                shared = self.detached(mine, "shared")
            self.assertEqual([True, True, True], [alive(p) for p in shared])  # a worktree another live run records is spared

    def wait_for_start(self):
        deadline = time.monotonic() + 30
        while not (self.seen.exists() and len(self.seen.read_text().split("\n")) == 6):
            self.assertLess(time.monotonic(), deadline, "the run never started")
            time.sleep(0.05)

    def test_stop_all_ends_a_run_on_another_thread(self):
        worker = threading.Thread(target=run_scope.run, args=(["bash", "scripts/validate.sh"],), kwargs={"cwd": self.repo, "stdout": subprocess.DEVNULL})
        worker.start()
        self.wait_for_start()
        run_scope.stop_all()
        worker.join(20)
        self.assertFalse(worker.is_alive())
        self.stopped()

    def test_stop_all_ends_a_run_that_is_still_starting_and_refuses_the_next(self):
        starting, go, started = threading.Event(), threading.Event(), []
        real = subprocess.Popen

        def slow(argv, *args, **kw):
            if argv[0] != "/bin/sleep":  # the process list is read through Popen too
                return real(argv, *args, **kw)
            starting.set()
            go.wait(20)
            started.append((real(argv, *args, **kw), kw["env"]["TMPDIR"]))
            return started[-1][0]

        with mock.patch.object(run_scope.subprocess, "Popen", slow):
            worker = threading.Thread(target=run_scope.run, args=(["/bin/sleep", "60"],))
            worker.start()
            self.assertTrue(starting.wait(20))
            stopper = threading.Thread(target=run_scope.stop_all)
            stopper.start()
            stopper.join(0.5)
            go.set()
            stopper.join(20)
            worker.join(20)
            with self.assertRaises(SystemExit):
                run_scope.run(["/bin/sleep", "60"])
        self.assertFalse(stopper.is_alive() or worker.is_alive())
        self.assertEqual(1, len(started))
        proc, folder = started[0]
        self.assertIsNotNone(proc.poll())
        self.assertFalse(os.path.exists(folder))

    def test_two_builders_log_and_post_nothing_for_their_stories_after_the_stop(self):
        running = temp_dir(self)
        nap = "import pathlib, sys, time; pathlib.Path(sys.argv[1]).touch(); time.sleep(60)"

        class Building(FakeIo):
            def build(self, i, wt, note):
                agent_loop.log_stage(f"story-{i['number']}", "repo", "building")
                run_scope.run([sys.executable, "-c", nap, str(running / str(i["number"]))])
                return {"done": False, "reason": "the builder crashed"}

        stories = [issue(1), issue(2)]
        drain_io = Building(stories)
        with ThreadPoolExecutor(len(stories)) as pool:
            builders = [pool.submit(cmd_drain.work_story, drain_io, story, cmd_drain.new_state(), mock.Mock()) for story in stories]
            try:
                deadline = time.monotonic() + 30
                while len(list(running.iterdir())) < len(stories):
                    self.assertLess(time.monotonic(), deadline, "the builders never started")
                    time.sleep(0.05)
                logged = agent_loop.run_log_lines()
            finally:
                run_scope.stop_all()
        self.assertEqual([SystemExit, SystemExit], [type(b.exception()) for b in builders])
        after = [line for line in agent_loop.run_log_lines() if line not in logged]
        self.assertEqual([], [line for line in after if "run-folder" not in line])  # the stop names the programs it ended, and nothing else logs
        self.assertEqual(([], [], []), (drain_io.comments, drain_io.released, drain_io.kept))

    def test_a_drain_whose_terminal_closes_ends_the_run_on_its_builder_thread(self):
        main, terminal = os.openpty()
        # nohup leaves SIGHUP ignored, and an ignored signal would never end the drain
        drain = subprocess.Popen([sys.executable, "-c", DRAINS], cwd=self.repo, stdin=subprocess.DEVNULL, stdout=terminal, stderr=terminal, start_new_session=True,
                                 preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL))
        os.close(terminal)
        self.addCleanup(drain.wait)
        self.addCleanup(drain.kill)
        try:
            self.wait_for_start()
        finally:
            os.close(main)  # every later write to the terminal fails
        drain.send_signal(signal.SIGHUP)
        self.assertEqual(130, drain.wait(120))  # a loaded full validation needs far more than the 0.4s it takes alone
        self.stopped()

    def test_a_runner_sent_sigterm_ends_the_run_on_its_way_out(self):
        code = (f"import sys; sys.path.insert(0, {str(REPO_ROOT / 'scripts')!r}); from lib import run_scope; "
                "run_scope.run(['bash', 'scripts/validate.sh'])")
        runner = subprocess.Popen([sys.executable, "-c", code], cwd=self.repo, stdout=subprocess.DEVNULL)
        self.addCleanup(runner.wait)
        self.addCleanup(runner.kill)
        self.wait_for_start()
        runner.terminate()
        self.assertEqual(128 + signal.SIGTERM, runner.wait(20))
        self.stopped()


INNER = ('python3 -c "import os, sys; print(os.path.realpath(sys.executable))" > "$SEEN"\n'
         'printf "%s\\n" "$PATH" "$TMPDIR" >> "$SEEN"\n')


class TestCurrentPython(Base):
    """A run's python3 is a current one even when an older python3 comes first on PATH (#1711)."""

    def setUp(self):
        super().setUp()
        self.old = temp_dir(self)
        (self.old / "python3").write_text("#!/bin/sh\necho 3 9\n")  # an old python3 that answers the version query and runs nothing else
        (self.old / "python3").chmod(0o755)
        self.extra = temp_dir(self)
        (self.repo / "scripts" / "inner.sh").write_text(INNER)
        self.script("bash scripts/inner.sh\n")

    def start(self, *front):
        """Run the script with `front` first on PATH, and return that PATH with the lines the script saw."""
        path = os.pathsep.join([*map(str, front), os.environ["PATH"]])
        with mock.patch.dict(os.environ, {"PATH": path}):
            run_scope.run(["bash", "scripts/validate.sh"], cwd=self.repo, stdout=subprocess.DEVNULL)
        return path, self.seen.read_text().splitlines()

    def test_a_script_that_starts_another_script_gets_the_runners_python3(self):
        path, (exe, run_path, tmp) = self.start(self.old, self.extra)
        self.assertEqual(os.path.realpath(sys.executable), exe)
        first, *rest = run_path.split(os.pathsep)
        self.assertEqual(path.split(os.pathsep), rest)  # every other entry keeps its order
        self.assertEqual(tmp, os.path.dirname(first))
        self.assertFalse(os.path.exists(tmp))  # the added folder went with the run folder
        self.assertFalse(os.path.exists(first))

    def test_a_current_python3_first_on_path_leaves_the_path_unchanged(self):
        good = temp_dir(self)
        os.symlink(sys.executable, good / "python3")
        path, (_, run_path, _) = self.start(good)
        self.assertEqual(path, run_path)

    def test_a_runner_below_the_minimum_leaves_the_path_unchanged(self):
        with mock.patch.object(run_scope, "MIN_PYTHON", (99, 0)):
            path, (_, run_path, _) = self.start(self.old)
        self.assertEqual(path, run_path)


class TestLongPaths(Base):
    def test_a_socket_under_the_run_folder_stays_within_the_limit_even_in_a_run_inside_a_run(self):
        bind = ("import os, socket, tempfile; path = os.path.join(tempfile.mkdtemp(prefix='olivercode-test-'), 'server.sock'); "
                "socket.socket(socket.AF_UNIX).bind(path); print(len(os.path.realpath(path)))")
        nested = (f"import sys; sys.path.insert(0, {str(REPO_ROOT / 'scripts')!r}); from lib import run_scope; "
                  f"sys.exit(run_scope.run([sys.executable, '-c', {bind!r}]).returncode)")
        for script in (bind, nested):
            done = run_scope.run([sys.executable, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.assertEqual(0, done.returncode, done.stdout)
            self.assertLess(int(done.stdout), 104)  # macOS's sun_path, the shorter of the two systems


class TestTempFolder(unittest.TestCase):
    """A run keeps its temp files in its own folder, named for its runner, and never takes the user temp folder for its own (#1617)."""

    def setUp(self):
        self.tmp = temp_dir(self)

    def test_a_run_keeps_claude_codes_temp_files_in_its_folder_and_removes_them_with_it(self):
        write = ("import os, pathlib; folder = pathlib.Path(os.environ['CLAUDE_CODE_TMPDIR']); (folder / 'claude-1' / 'scratchpad').mkdir(parents=True); "
                 "(folder / 'claude-1' / 'scratchpad' / 'note').write_text('x'); print(folder, os.environ['TMPDIR'])")
        with mock.patch.object(run_scope, "BASE", str(self.tmp)), mock.patch.dict(os.environ, {"CLAUDE_CODE_TMPDIR": "/elsewhere"}):
            done = run_scope.run([sys.executable, "-c", write], stdout=subprocess.PIPE, text=True)
        folder, tmpdir = done.stdout.split()
        self.assertEqual((0, tmpdir, str(self.tmp)), (done.returncode, folder, os.path.dirname(folder)))
        self.assertEqual([], list(self.tmp.iterdir()))

    def test_the_user_temp_folder_is_the_systems_and_never_a_runs_own(self):
        with mock.patch.dict(os.environ, {"TMPDIR": str(self.tmp)}), mock.patch.object(run_scope.sys, "platform", "darwin"):
            with mock.patch.object(run_scope.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "/var/folders/x/T/\n", "")) as asked:
                self.assertEqual("/var/folders/x/T", run_scope.user_temp())
            self.assertEqual(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], asked.call_args.args[0])
        with mock.patch.dict(os.environ, {"TMPDIR": str(self.tmp)}), mock.patch.object(run_scope.sys, "platform", "linux"):
            self.assertEqual(run_scope.BASE, run_scope.user_temp())

    def test_a_run_folder_is_named_for_its_runner_and_a_run_removes_its_own(self):
        with mock.patch.object(run_scope, "BASE", str(self.tmp)):
            run = run_scope._Run()
            self.assertTrue(os.path.basename(run.folder).startswith(f"oc-run-{os.getpid()}-"))
            run.close()
        self.assertFalse(os.path.exists(run.folder))


class TestHolders(unittest.TestCase):
    """The holder check names an entry a process holds open or works in, with links resolved, and raises when it cannot list processes (#1638)."""

    def test_an_open_file_and_a_working_folder_are_held_through_a_link_and_a_free_entry_is_not(self):
        tmp = temp_dir(self, resolve=True)
        for name in ("opened", "working", "free"):
            (tmp / name).mkdir()
        (tmp / "way").symlink_to(tmp)
        # as `lsof -Fn` prints them: a process line, then each descriptor with its name. One name goes through the link, one only shares a prefix
        listing = f"p7\nfcwd\nn{tmp}/way/working\nf3\nn{tmp}/opened/file\nf4\nn{tmp}/free-too\n"
        asked = [tmp / "way" / "opened", tmp / "working", tmp / "way" / "free"]
        with mock.patch.object(run_scope.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, listing, "")):
            self.assertEqual(set(asked[:2]), run_scope.held(asked))

    def test_a_listing_that_fails_is_empty_or_runs_too_long_raises(self):
        for outcome in (subprocess.CompletedProcess([], 1, "n/tmp/x\n", "denied"), subprocess.CompletedProcess([], 0, "", ""),
                        subprocess.TimeoutExpired("lsof", 60), FileNotFoundError("lsof")):
            with self.subTest(outcome=outcome), mock.patch.object(run_scope.subprocess, "run", side_effect=[outcome]):
                with self.assertRaises(OSError):
                    run_scope.held([Path("/tmp/x")])
