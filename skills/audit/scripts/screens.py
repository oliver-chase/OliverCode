#!/usr/bin/env python3
"""The audit's screen checks: start an app on made-up data in its own Chrome, sealed from the internet and the owner's records.

Usage:
    screens.py [repo]    # starts the app the `screenApp` key of docs/backlog-config.json names, presses every control once, prints the table `table` makes (what did nothing, raised an error or differs from its Controls line, with what was reached, left unpressed or not run), stops it
`screenApp` is one command, read from the default branch, with `{port}` where the app takes its port, such as
`python3 -m http.server {port} --bind 127.0.0.1`. The repo's start command must serve made-up data only. It runs sealed, and Chrome runs in
a new profile folder with every address but this computer's refused (a dead proxy) and stand-ins on PATH for `open`, `osascript`, `lp` and `pbcopy`.
A start that cannot prove the refusal is "App not opened", never a pass. stop_app ends both processes and removes the folder.
press_controls loads the app fresh for each control it finds by standard roles (visible, enabled, so open dialogs count), presses it once and counts a DOM or field change, focus move, scroll,
route change, dialog, download, copy, print or submit as an effect. A control with no effect is dead, one that raises a page error is named with it. Limits leave controls unpressed, and the count says how many.
Tests: python3 -m unittest test_screens   (from this scripts/ folder)
"""

import json
import os
import re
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
from lib import agent_loop, intake, model
from lib.cli import gap_line

CHROMES = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "google-chrome", "chromium", "chromium-browser", "chrome"]
STAND_INS = ("open", "osascript", "lp", "pbcopy")  # commands that open windows, print or copy, which a check must never run
OUTSIDE = "http://192.0.2.1/"  # a documentation-only address, asked for to prove it is refused
WAIT = 30  # seconds the app and Chrome get to answer
MAX_PRESSES = 100  # controls pressed in one run
MAX_SECONDS = 120  # seconds one run of presses may take
# One page script finds the controls, and with press=true presses the one at `index`. A real click would focus it, so the click is made by script and only a focus change the app makes counts.
PRESS_JS = r"""(async (index, press) => {
  const shown = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e); return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && !e.disabled && e.getAttribute('aria-disabled') !== 'true' && !e.closest('[inert]'); };
  const label = e => (e.getAttribute('aria-label') || e.textContent || e.value || e.id || e.tagName).trim().replace(/\s+/g, ' ').slice(0, 60);
  const all = [...document.querySelectorAll('button, a[href], summary, input[type=button], input[type=submit], input[type=reset], [role=button], [role=link], [role=tab], [role=menuitem], [role=checkbox], [role=switch]')].filter(shown);
  if (index >= all.length) return {total: all.length};
  const el = all[index];
  const out = {total: all.length, screen: location.pathname + location.search, control: label(el), names: all.map(label)};
  if (!press) return out;
  let effect = '';
  const mark = k => { effect = effect || k; }, errors = [];
  const vals = () => [...document.querySelectorAll('input, textarea, select')].map(i => i.type === 'checkbox' || i.type === 'radio' ? i.checked : i.value).join('\u0001');
  const before = vals(), focus = document.activeElement, y = scrollY;
  addEventListener('error', e => errors.push(e.message || 'error'));
  addEventListener('unhandledrejection', e => errors.push(String(e.reason)));
  addEventListener('scroll', () => mark('scroll'), true);
  addEventListener('hashchange', () => mark('navigation'));
  addEventListener('submit', () => mark('submit'), true);
  for (const n of ['alert', 'confirm', 'prompt']) window[n] = () => { mark('dialog'); return n === 'confirm' ? false : null; };
  window.print = () => mark('print');
  document.execCommand = c => { if (c === 'copy' || c === 'cut') mark('copy'); return true; };
  if (navigator.clipboard) navigator.clipboard.writeText = async () => mark('copy');
  for (const f of ['pushState', 'replaceState']) { const o = history[f]; history[f] = function () { mark('navigation'); return o.apply(this, arguments); }; }
  const click = HTMLAnchorElement.prototype.click;
  HTMLAnchorElement.prototype.click = function () { if (this.hasAttribute('download')) mark('download'); return click.call(this); };
  addEventListener('click', e => { const a = e.target.closest && e.target.closest('a[download]'); if (a) mark('download'); }, true);
  const seen = new MutationObserver(() => mark('change'));
  seen.observe(document, {subtree: true, childList: true, attributes: true, characterData: true});
  el.click();
  await new Promise(r => setTimeout(r, 300));
  if (vals() !== before) mark('change');
  if (document.activeElement !== focus) mark('focus');
  if (scrollY !== y) mark('scroll');
  return Object.assign(out, {effect, errors});
})"""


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
        procs.append(subprocess.Popen(flags, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, preexec_fn=to_fds, pass_fds=(3, 4), start_new_session=True))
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


def _load(app: App) -> None:
    """Load the app's address again so each press starts from the app's own made-up data."""
    app.send("Page.navigate", {"url": app.url})
    end = time.time() + WAIT
    while time.time() < end and _page(app, "document.readyState") != "complete":
        time.sleep(0.1)


def _page(app: App, expression: str):
    return app.send("Runtime.evaluate", {"expression": expression, "awaitPromise": True, "returnByValue": True}).get("result", {}).get("value")


def press_controls(app: App, limit: int = MAX_PRESSES, seconds: float = MAX_SECONDS) -> dict:
    """Press each control once from a fresh load. Returns {"pressed", "unpressed", "left", "screens", "effects", "dead", "errors"}: "left" names the controls the limits
    leave and "unpressed" counts them, "screens" the paths reached, "effects" each press as {"screen", "control", "effect"}, "dead" and "errors" each {"screen", "control", "detail"}.
    A press that unloads the page is a navigation, an effect."""
    result = {"pressed": 0, "unpressed": 0, "left": [], "screens": [], "effects": [], "dead": [], "errors": []}
    end = time.time() + seconds
    index, total = 0, 1
    while index < total:
        if result["pressed"] >= limit or time.time() > end:
            _load(app)
            result["left"] = ((_page(app, f"{PRESS_JS}({index}, false)") or {}).get("names") or [])[index:]
            result["unpressed"] = len(result["left"])
            break
        _load(app)
        info = _page(app, f"{PRESS_JS}({index}, false)")
        if not isinstance(info, dict):
            raise AppNotOpened("Chrome gave no answer from the page")
        total = info["total"]
        if index >= total:
            break
        if info["screen"] not in result["screens"]:
            result["screens"].append(info["screen"])
        entry = {"screen": info["screen"], "control": info["control"], "detail": ""}
        pressed = _page(app, f"{PRESS_JS}({index}, true)")
        result["pressed"] += 1
        index += 1
        effect = pressed["effect"] if isinstance(pressed, dict) else "navigation"  # a page that unloaded navigated
        result["effects"].append({**entry, "effect": effect})
        if isinstance(pressed, dict) and pressed["errors"]:
            result["errors"].append({**entry, "detail": pressed["errors"][0]})
        elif not effect:
            result["dead"].append(entry)
    return result


# shortcut: a claim word is matched by keyword and only a download, copy, print or dialog claim is checked against its effect; any other claim needs some effect, upgrade when audits show misses
CLAIMS = ((r"download|export", {"download"}), (r"\bcop(y|ies)\b", {"copy"}), (r"\bprint", {"print"}), (r"dialog|confirm|\basks?\b", {"dialog"}))


def _clauses(bodies):
    """Each control clause of the bodies' Controls lines, such as `Save button saves the name`."""
    lines = (intake.screens(b)[1]["Controls"] for b in bodies)
    return [c.strip() for line in lines if line and not intake.NO_SCREEN.match(line) for c in line.split(",") if c.strip()]


def _wrong_lines(effects, clauses):
    """(the controls whose effect is not what their line says, each as a row, the controls with no line)."""
    wrong, bare = [], []
    for e in effects:
        line = next((c for c in clauses if c.lower().startswith(e["control"].lower())), None)
        if line is None:
            bare.append(e["control"])
            continue
        claim = next((ok for word, ok in CLAIMS if re.search(word, line, re.I)), None)
        if not e["effect"] or claim and e["effect"] not in claim:
            wrong.append({"screen": e["screen"], "control": e["control"], "what": f"line `{line}`, effect {e['effect'] or 'none'}"})
    return wrong, bare


def audit(repo, bodies=()):
    """The record of a screens audit of REPO: start the app, press every control, check each against the Controls lines of BODIES (story texts) and run the repo's drawing comparison.
    Keys: opened, gap (why not, as a gap line), screens, pressed, left, wrong (rows of screen, control, what), no_line, comparison (a failure's output, or a "did not run" reason, else "")."""
    rec = {"opened": False, "gap": "", "screens": [], "pressed": 0, "left": [], "wrong": [], "no_line": [], "comparison": ""}
    command = app_command(repo)
    if not command:
        likely = detect_command(repo)
        hint = f"name `screenApp` in docs/backlog-config.json on the default branch, likely `{likely}`" if likely else "name `screenApp` in docs/backlog-config.json on the default branch"
        rec["gap"] = gap_line("App not opened: no `screenApp` command is named, so nothing was run", hint)
        return rec
    try:
        app = start_app(repo, command)
    except AppNotOpened as err:
        rec["gap"] = gap_line(str(err), "fix the `screenApp` command or this computer, then run it again")
        return rec
    try:
        found = press_controls(app)
    except AppNotOpened as err:
        rec["gap"] = gap_line(str(err), "run it again")
        return rec
    finally:
        stop_app(app)
    wrong, bare = _wrong_lines(found["effects"], _clauses(bodies))
    drawn = [d for b in bodies if (d := intake.screens(b)[1]["Screens"]) and not intake.NO_SCREEN.match(d)]
    story = "Screens: " + " ".join(drawn).replace(",", " ") if drawn else ""
    rec.update(opened=True, screens=found["screens"], pressed=found["pressed"], left=found["left"], no_line=bare,
               wrong=[{**d, "what": "did nothing"} for d in found["dead"]] + [{**d, "what": f"raised a page error: {d['detail']}"} for d in found["errors"]] + wrong)
    rec["comparison"] = agent_loop.sandbox_check(repo, story) if agent_loop.sandbox_check_command(repo, story) else "did not run: no `sandboxCheck` command is named, or it names no drawing"
    return rec


def table(rec):
    """The record as text: what is wrong first, then each screen reached, control left unpressed and check that did not run."""
    if not rec["opened"]:
        return f"{rec['gap']}\nDid not run: every screen check"
    rows = ["| Screen | Control | What is wrong |", "|---|---|---|"] + [f"| {w['screen']} | `{w['control']}` | {w['what']} |" for w in rec["wrong"]]
    comparison = rec["comparison"]
    result = "passed" if not comparison else comparison if comparison.startswith("did not run") else f"did not pass: {comparison}"
    return "\n".join([*(rows if rec["wrong"] else ["Nothing wrong found."]),
                      f"Screens reached: {', '.join(rec['screens']) or 'none'}. Pressed {rec['pressed']} controls.",
                      f"Left unpressed: {', '.join(f'`{c}`' for c in rec['left']) or 'none'}.",
                      f"No line: {', '.join(f'`{c}`' for c in rec['no_line']) or 'none'}.",
                      f"Drawing comparison: {result}."])


def main(argv: list[str]) -> int:
    rec = audit(argv[0] if argv else ".")
    print(table(rec))
    return 0 if rec["opened"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
