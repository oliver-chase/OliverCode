#!/usr/bin/env python3
"""The audit's screen checks: start an app on made-up data in its own Chrome, sealed from the internet and the owner's records.

Usage:
    screens.py [repo]    # starts the app the `screenApp` key of docs/backlog-config.json names, prints its address, stops it
`screenApp` is one command, read from the default branch, with `{port}` where the app takes its port, such as
`python3 -m http.server {port} --bind 127.0.0.1`. The repo's start command must serve made-up data only. It runs sealed, and Chrome runs in
a new profile folder with every address but this computer's refused (a dead proxy) and stand-ins on PATH for `open`, `osascript`, `lp` and `pbcopy`.
A start that cannot prove the refusal is "App not opened", never a pass. stop_app ends both processes and removes the folder.
Tests: python3 -m unittest test_screens   (from this scripts/ folder)
"""

import json
import os
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))  # OliverCode's lib
from lib import agent_loop, model
from lib.cli import gap_line

CHROMES = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "google-chrome", "chromium", "chromium-browser", "chrome"]
STAND_INS = ("open", "osascript", "lp", "pbcopy")  # commands that open windows, print or copy, which a check must never run
OUTSIDE = "http://192.0.2.1/"  # a documentation-only address, asked for to prove it is refused
WAIT = 30  # seconds the app and Chrome get to answer


class AppNotOpened(RuntimeError):
    """The app could not be opened. The message says why."""

    def __init__(self, reason: str):
        super().__init__(f"App not opened: {reason}")


class App:
    """A running app: its address, and `send` for one Chrome command over the pipe."""

    def __init__(self, base: Path, procs: list[subprocess.Popen], url: str):
        self.base, self.procs, self.url = base, procs, url
        self.chrome_pid = 0
        self._to = self._from = -1
        self._buf = b""
        self._id = 0
        self.session = ""

    def send(self, method: str, params: dict | None = None, session: str | None = None) -> dict:
        """The result of one Chrome command in the page, or the error it answered."""
        self._id += 1
        message = {"id": self._id, "method": method, "params": params or {}}
        if (session := self.session if session is None else session):
            message["sessionId"] = session
        try:
            os.write(self._to, json.dumps(message).encode() + b"\0")
        except OSError:
            raise AppNotOpened("Chrome closed before it could be driven") from None
        end = time.time() + WAIT
        while time.time() < end:
            while b"\0" in self._buf:
                raw, self._buf = self._buf.split(b"\0", 1)
                got = json.loads(raw)
                if got.get("id") == self._id:
                    return got.get("result") or got.get("error") or {}
            if select.select([self._from], [], [], 0.2)[0]:
                data = os.read(self._from, 65536)
                if not data:
                    raise AppNotOpened("Chrome closed its pipe")
                self._buf += data
        raise AppNotOpened(f"Chrome gave no answer to {method} in {WAIT} seconds")


def detect_command(repo: str | Path) -> str:
    """The likely start command of the repo, or '' when nothing in it says."""
    repo = Path(repo)
    try:
        scripts = json.loads((repo / "package.json").read_text()).get("scripts", {})
    except (OSError, ValueError, AttributeError):
        scripts = {}
    for name in ("dev", "start", "serve"):
        if name in scripts:
            return f"npm run {name}"
    if (repo / "manage.py").exists():
        return "python3 manage.py runserver {port}"
    if (repo / "index.html").exists():
        return "python3 -m http.server {port} --bind 127.0.0.1"
    return ""


def app_command(repo: str | Path) -> list[str]:
    """The argv of the `screenApp` key as the default branch holds it, else []."""
    command = agent_loop.default_branch_config(str(repo), "screenApp")
    try:
        return shlex.split(command) if isinstance(command, str) else []
    except ValueError:
        return []


def _chrome() -> str:
    for name in CHROMES:
        if found := shutil.which(name):
            return found
    raise AppNotOpened("no Chrome was found on this computer")


def _stop(procs: list[subprocess.Popen]) -> None:
    for proc in procs:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.wait()


def stop_app(app: App) -> None:
    """End the app and Chrome with their children, and remove the profile folder and stand-ins."""
    _stop(app.procs)
    for fd in (app._to, app._from):
        if fd >= 0:
            os.close(fd)
    shutil.rmtree(app.base, ignore_errors=True)


def start_app(repo: str | Path, argv: list[str]) -> App:
    """Start `argv` in `repo` sealed, with `{port}` filled in, and open it in a new Chrome. Raises AppNotOpened, and leaves nothing running or on disk then."""
    if not argv:
        raise AppNotOpened("no `screenApp` command is named")
    chrome = _chrome()
    base = Path(tempfile.mkdtemp(prefix="screens-"))
    procs: list[subprocess.Popen] = []
    app = None
    try:
        bin_dir = base / "bin"
        bin_dir.mkdir()
        for name in STAND_INS:
            (bin_dir / name).write_text("#!/bin/sh\nexit 0\n")
            (bin_dir / name).chmod(0o755)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        argv = [a.replace("{port}", str(port)) for a in argv]
        sealed, env = model.sealed(argv, repo)
        env.update(PATH=f"{bin_dir}{os.pathsep}{env.get('PATH', '')}", PORT=str(port))
        with open(base / "app.log", "w") as log:
            procs.append(subprocess.Popen(sealed, cwd=repo, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True))
        end = time.time() + WAIT
        while True:
            if (code := procs[0].poll()) is not None:
                raise AppNotOpened(f"`{shlex.join(argv)}` exited {code}: {(base / 'app.log').read_text(errors='replace')[-400:].strip()}")
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
                break
            except OSError:
                if time.time() > end:
                    raise AppNotOpened(f"`{shlex.join(argv)}` did not answer on port {port} in {WAIT} seconds")
                time.sleep(0.2)
        in_r, in_w = os.pipe()   # Chrome reads our commands on fd 3 and answers on fd 4
        out_r, out_w = os.pipe()

        def to_fds():
            os.dup2(in_r, 3)
            os.dup2(out_w, 4)

        flags = [chrome, "--headless=new", "--remote-debugging-pipe", f"--user-data-dir={base / 'profile'}", "--use-mock-keychain", "--password-store=basic",
                 "--no-first-run", "--no-default-browser-check", "--proxy-server=http://127.0.0.1:9", "--proxy-bypass-list=127.0.0.1;localhost", "about:blank"]
        procs.append(subprocess.Popen(flags, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, preexec_fn=to_fds, start_new_session=True))
        os.close(in_r)
        os.close(out_w)
        app = App(base, procs, f"http://127.0.0.1:{port}/")
        app._to, app._from = in_w, out_r
        app.chrome_pid = procs[1].pid
        target = app.send("Target.createTarget", {"url": "about:blank"}, session="")
        app.session = app.send("Target.attachToTarget", {"targetId": target.get("targetId", ""), "flatten": True}, session="").get("sessionId", "")
        if not app.session:
            raise AppNotOpened("Chrome gave no page to drive")
        if not app.send("Page.navigate", {"url": OUTSIDE}).get("errorText"):
            raise AppNotOpened("this computer cannot block outside traffic, so nothing was opened")
        if error := app.send("Page.navigate", {"url": app.url}).get("errorText"):
            raise AppNotOpened(f"Chrome could not open {app.url}: {error}")
        return app
    except BaseException:
        if app:
            stop_app(app)
        else:
            _stop(procs)
            shutil.rmtree(base, ignore_errors=True)
        raise


def main(argv: list[str]) -> int:
    repo = argv[0] if argv else "."
    command = app_command(repo)
    if not command:
        likely = detect_command(repo)
        hint = f"name `screenApp` in docs/backlog-config.json on the default branch, likely `{likely}`" if likely else "name `screenApp` in docs/backlog-config.json on the default branch"
        print(gap_line("App not opened: no `screenApp` command is named, so nothing was run", hint))
        return 1
    try:
        app = start_app(repo, command)
    except AppNotOpened as err:
        print(gap_line(str(err), "fix the `screenApp` command or this computer, then run it again"))
        return 1
    print(f"App open at {app.url}")
    stop_app(app)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
