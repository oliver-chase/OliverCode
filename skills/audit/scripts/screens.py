#!/usr/bin/env python3
"""The audit's screen checks: start an app on made-up data in its own Chrome, sealed from the internet and the owner's records.

Usage:
    screens.py [repo]    # starts the app the `screenApp` key of docs/backlog-config.json names, presses every control once, prints the table `table` makes (what did nothing, raised an error or differs from its Controls line, with what was reached, left unpressed or not run), stops it
`screenApp` is one command, read from the default branch, with `{port}` where the app takes its port, such as
`python3 -m http.server {port} --bind 127.0.0.1`. The repo's start command must serve made-up data only. It runs sealed, and Chrome runs in
a new profile folder with every address but this computer's refused (a dead proxy) and stand-ins on PATH for `open`, `osascript`, `lp` and `pbcopy`.
A start that cannot prove the refusal is "App not opened", never a pass. stop_app ends both processes and removes the folder.
audit first loads and reloads the app and waits RELOAD_WAIT seconds: one that stopped is named "the app stopped after a reload", and is started again before each later load. An address that answers an error is waited on as not started, and after WAIT seconds opened on that answer and noted in "Not checked".
press_controls walks breadth first: it loads the app fresh for each control it finds by standard roles (visible, enabled, and only an open dialog's own when one is open), presses it once and opens the screens and dialogs it reaches, each control of the first screen and one per name on a later screen, up to WALK_PRESSES and WALK_SECONDS. A step is stored by name and which one of that name it is, and a mismatch puts the starting SCREENS_DATA back and tries once more. It counts a DOM or field change, focus move, scroll,
route change, dialog, download, copy, print or submit as an effect. A control with no effect is dead, one that raises a page error is named with it. Limits leave controls unpressed, and the count says how many.
probe_text_survival then types a marker into each form and leaves it by Cancel, Escape, a click outside, the reload shortcut and closing the window, and presses its save: a form that loses the marker (not warned first, not
kept in its page, storage or the SCREENS_DATA folder the app is started with) is named with the way out, and a save not kept after a reload or after the app is started again on that folder is named lost. An app that writes nothing to SCREENS_DATA has its restart "not checked".
probe_failure_states then presses each save with the connection cut (a save that makes a request and shows nothing is named), opens the app on its SCREENS_DATA folder damaged, emptied and made very large (a blank page, a page error, an app that will not start or data rewritten on opening is named, and no data to change is "not checked"), and presses each control with no connection. The folder is put back after.
probe_layout then measures each screen reached at 360, 768, 1024, 1440 and 1920 wide in light and dark: a page that runs past the screen edge (a box that scrolls on its own is not named) or an id used twice is a fault, as is a control Tab never reaches.
At 1024 in light it lists, for a person to judge, the font sizes in use, buttons, links and fields drawn more than one way, and pop-ups that differ.
Tests: python3 -m unittest test_screens   (from this scripts/ folder)
"""

import contextlib
import http.client
import itertools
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
from urllib.parse import parse_qsl, urljoin, urlsplit, urlunsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))  # OliverCode's lib
from lib import agent_loop, intake, model
from lib.cli import gap_line

CHROMES = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "google-chrome", "chromium", "chromium-browser", "chrome"]
STAND_INS = ("open", "osascript", "lp", "pbcopy")  # commands that open windows, print or copy, which a check must never run
OUTSIDE = "http://192.0.2.1/"  # a documentation-only address, asked for to prove it is refused
WAIT = 30  # seconds the app and Chrome get to answer
RELOAD_WAIT = 5  # seconds after a reload the app is looked at again
SCRATCH = ("-wal", "-shm", "-journal")  # the scratch files of SQLite, which the app makes again
MAX_PRESSES = 100  # Tab presses in _unreached and pop-up controls opened in probe_layout
MAX_SECONDS = 120  # seconds one run of presses may take
WALK_PRESSES = 400  # controls the walk of press_controls presses
WALK_SECONDS = 20 * 60  # seconds that walk may take
NO_FILES = "the app wrote no SCREENS_DATA files, so its data could not be put back after a press changed it"
DESTROYS = re.compile(r"\b(delete|remove|clear|reset)\b", re.I)  # a control that may destroy data the walk cannot put back
MAX_PROBES = 100  # form exits and saves tried in one run
QUIET = 1.2  # seconds the number of controls must stay the same before a page counts as drawn
LARGE = 20_000_000  # bytes a very large data file grows to
WIDTHS = (360, 768, 1024, 1440, 1920)  # pixels wide a screen is measured at, each in light and dark
LOOK = (1024, "light")  # the width and scheme the component system is measured at
WAYS = ("Cancel", "Escape", "a click outside", "the reload shortcut", "closing the window")  # the ways a person leaves a form
# One page script finds the controls, and with press=true presses the one at `index`. A real click would focus it, so the click is made by script and only a focus change the app makes counts.
SHOWN_JS = "const shown = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e); return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && !e.disabled && e.getAttribute('aria-disabled') !== 'true' && !e.closest('[inert]'); };\n"
PRESS_JS = "(async (index, press) => {\n" + SHOWN_JS + r"""
  const label = e => (e.getAttribute('aria-label') || e.textContent || e.value || e.id || e.tagName).trim().replace(/\s+/g, ' ').slice(0, 60);
  const dialog = [...document.querySelectorAll('dialog[open], [role=dialog], [role=alertdialog]')].filter(shown).pop();  // with a dialog open only its own controls count
  const all = [...document.querySelectorAll('button, a[href], summary, input[type=button], input[type=submit], input[type=reset], [role=button], [role=link], [role=tab], [role=menuitem], [role=checkbox], [role=switch]')].filter(shown).filter(e => !dialog || dialog.contains(e));
  const base = {total: all.length, screen: location.pathname + location.search, hash: location.hash, url: location.href, error: !!document.getElementById('main-frame-error'), names: all.map(label),
    dialog: dialog ? (dialog.getAttribute('aria-label') || dialog.id || ((dialog.querySelector('h1, h2, h3, h4, legend') || {}).textContent || 'dialog').trim()) : ''};
  if (index >= all.length) return base;
  const el = all[index];
  const out = Object.assign(base, {control: label(el)});
  if (!press) return out;
  let effect = '';
  const mark = k => { effect = effect || k; }, errors = [];
  const vals = () => [...document.querySelectorAll('input, textarea, select')].map(i => i.type === 'checkbox' || i.type === 'radio' ? i.checked : i.value).join('\u0001');
  const dialogs = () => [...document.querySelectorAll('dialog[open], [role=dialog], [role=alertdialog]')].filter(shown).length;
  const before = vals(), focus = document.activeElement, y = scrollY, asked = dialogs();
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
  const click = HTMLAnchorElement.prototype.click, inputClick = HTMLInputElement.prototype.click;
  HTMLAnchorElement.prototype.click = function () { if (this.hasAttribute('download')) mark('download'); return click.call(this); };
  HTMLInputElement.prototype.click = function () { if (this.type === 'file') mark('dialog'); return inputClick.call(this); };  // a file picker opens a dialog for the person
  addEventListener('click', e => { const a = e.target.closest && e.target.closest('a[download]'); if (a) mark('download'); }, true);
  const seen = new MutationObserver(() => mark('change'));
  seen.observe(document, {subtree: true, childList: true, attributes: true, characterData: true});
  if (el.hash && el.href.split('#')[0] === location.href.split('#')[0] && document.getElementById(el.hash.slice(1))) mark('navigation');  // a link to a place already shown changes nothing, so no hashchange comes
  el.click();
  await new Promise(r => setTimeout(r, 300));
  if (vals() !== before) mark('change');
  if (document.activeElement !== focus) mark('focus');
  if (scrollY !== y) mark('scroll');
  if (dialogs() > asked && (effect === '' || effect === 'change')) effect = 'dialog';  // the page's own dialog element or role opened, as a DOM change would also say
  return Object.assign(out, {effect, errors});
})"""
# One page script for the form probe. 'list' names each form (a form, dialog or the page around a visible text field), 'type' focuses the field of form g and makes any dialog or
# confirm ask-and-stay, 'cancel', 'save' and 'outside' act on form g, 'net' counts the requests the page makes, 'seen' is what a person sees, the dialogs asked and the requests made, 'warn' says whether the page would warn before unloading, 'snap' is every place the page keeps text.
PROBE_JS = "((op, g) => {\n" + SHOWN_JS + r"""
  if (op === 'snap') {
    const out = [document.body ? document.body.textContent : '', ...[...document.querySelectorAll('input, textarea, select')].map(i => i.value)];
    for (const s of ['localStorage', 'sessionStorage']) { try { out.push(JSON.stringify(window[s])); } catch (e) {} }
    return out.join('\n') + document.cookie;
  }
  if (op === 'net') {
    window.__sent = 0; const f = fetch, s = XMLHttpRequest.prototype.send;
    window.fetch = function () { window.__sent++; return f.apply(this, arguments); };
    XMLHttpRequest.prototype.send = function () { window.__sent++; return s.apply(this, arguments); };
    return true;
  }
  if (op === 'seen') return [document.body ? document.body.innerText : '', window.__asked || 0, window.__sent || 0];
  if (op === 'warn') {
    const e = new Event('beforeunload', {cancelable: true}); let set = false;
    Object.defineProperty(e, 'returnValue', {get: () => '', set: () => { set = true; }});
    window.dispatchEvent(e);
    return !!(e.defaultPrevented || set || (typeof onbeforeunload === 'function' && onbeforeunload(e)));
  }
  const kinds = 'textarea, input:not([type]), input[type=text], input[type=email], input[type=url], input[type=tel], [contenteditable=true], [contenteditable=""]';
  const forms = [];
  for (const f of [...document.querySelectorAll(kinds)].filter(shown)) { const r = f.closest('form, dialog, [role=dialog]') || document.body; if (!forms.some(x => x.root === r)) forms.push({root: r, field: f}); }
  const button = (root, re) => [...root.querySelectorAll('button, [role=button], input[type=button], input[type=submit]')].filter(shown).find(b => re.test((b.getAttribute('aria-label') || b.textContent || b.value || '').trim()));
  if (op === 'list') return forms.map(({root, field}) => ({screen: location.pathname + location.search, form: root.id || root.getAttribute('aria-label') || field.name || field.placeholder || field.id || root.tagName.toLowerCase()}));
  const {root, field} = forms[g] || {};
  if (!root) return null;
  if (op === 'type') { window.__asked = 0; for (const n of ['alert', 'confirm', 'prompt']) window[n] = () => { window.__asked++; return false; }; field.focus(); return true; }
  if (op === 'outside') { const r = root.getBoundingClientRect(); return root === document.body ? null : [[3, 3], [innerWidth - 3, 3], [3, innerHeight - 3], [innerWidth - 3, innerHeight - 3]].find(([x, y]) => x < r.left || x > r.right || y < r.top || y > r.bottom) || null; }
  const b = button(root, op === 'cancel' ? /cancel|close|discard|dismiss|back/i : /\b(save|submit|send|add|create|post|ok|done|update)\b/i);
  if (b) b.click();
  return !!b;
})"""
# What a page that opened on hard data shows: its errors from the start of the load, and whether nothing is drawn.
ERRORS_JS = "window.__errs = []; addEventListener('error', e => __errs.push(e.message || 'error')); addEventListener('unhandledrejection', e => __errs.push(String(e.reason)));"
BLANK_JS = "(!document.body || !document.body.innerText.trim() && !document.body.querySelector('img, canvas, svg, input, textarea, select, button, video'))"

# One page script measures the screen as drawn now: how far it runs past the edge and which boxes do it (not one inside a box that scrolls), ids used twice, the font sizes, the looks of buttons, links and fields, and pop-ups.
LAYOUT_JS = "(() => {\n" + SHOWN_JS + r"""
  const edge = p => p === document.body || p === document.documentElement;
  const clipped = e => { for (let p = e.parentElement; p && !edge(p); p = p.parentElement) if (getComputedStyle(p).overflowX !== 'visible') return true; return false; };
  const name = e => e.tagName.toLowerCase() + (e.id ? '#' + e.id : '');
  const look = e => { const s = getComputedStyle(e); return [s.fontSize, s.color, s.backgroundColor, s.borderRadius, s.borderTopWidth, s.paddingTop, s.paddingLeft, s.boxShadow].join('|');};
  const count = (list, key) => { const m = {}; for (const e of list) { const k = key(e); m[k] = (m[k] || 0) + 1; } return m; };
  const boxes = [...document.body.querySelectorAll('*')].filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
  const past = boxes.filter(e => { const r = e.getBoundingClientRect(); return (r.right > innerWidth + 1 && r.left < innerWidth || r.left < -1 && r.right > 0) && !clipped(e) && getComputedStyle(e).position !== 'fixed'; });
  const ids = count(document.querySelectorAll('[id]'), e => e.id);
  const kinds = {button: 'button, [role=button], input[type=button], input[type=submit]', link: 'a[href]', field: 'input:not([type=button]):not([type=submit]):not([type=checkbox]):not([type=radio]):not([type=hidden]), textarea, select'};
  return {over: document.documentElement.scrollWidth - innerWidth, who: past.filter(e => !past.includes(e.parentElement)).slice(0, 3).map(name),
    ids: Object.keys(ids).filter(i => ids[i] > 1).map(i => [i, ids[i]]),
    sizes: count(boxes.filter(e => [...e.childNodes].some(n => n.nodeType === 3 && n.textContent.trim())), e => getComputedStyle(e).fontSize),
    parts: Object.fromEntries(Object.entries(kinds).map(([k, q]) => [k, count([...document.querySelectorAll(q)].filter(shown), look)])),
    popups: [...document.querySelectorAll('dialog[open], [role=dialog], [role=alertdialog], [aria-modal=true]')].filter(shown).map(look)};
})()"""
# 'start' begins counting what Tab focuses and returns how many controls a person could aim at, 'left' names those Tab never reached (null when Tab moved no focus at all, so nothing can be judged).
KEYS_JS = "((op) => {\n" + SHOWN_JS + r"""
  const aim = 'button, a[href], input:not([type=hidden]), select, textarea, summary, [role=button], [role=link], [role=tab], [role=menuitem], [role=checkbox], [role=switch], [onclick]';
  const targets = () => [...document.querySelectorAll('*')].filter(e => shown(e) && (e.matches(aim) || getComputedStyle(e).cursor === 'pointer'));
  if (op === 'start') { window.__focused = new Set(); addEventListener('focusin', e => window.__focused.add(e.target)); if (document.activeElement) document.activeElement.blur(); return targets().length; }
  const got = [...window.__focused];
  if (!got.length) return null;
  return targets().filter(e => !got.some(f => e === f || e.contains(f) || f.contains(e))).map(e => (e.getAttribute('aria-label') || e.textContent || e.id || e.tagName).trim().replace(/\s+/g, ' ').slice(0, 60));
})"""


class AppNotOpened(RuntimeError):
    """The app could not be opened. The message says why."""

    def __init__(self, reason: str):
        super().__init__(f"App not opened: {reason}")


class App:
    """A running app: its address, and `send` for one Chrome command over the pipe."""

    def __init__(self, base: Path, procs: list[subprocess.Popen], url: str):
        self.base, self.procs, self.url = base, procs, url
        self.forms = None  # the walk of _forms, made once
        self.untried: list[str] = []  # the controls that walk did not open
        self._to = self._from = -1
        self._buf = b""
        self._id = 0
        self.session = ""
        self.data = base / "data"  # SCREENS_DATA: the folder the app is asked to keep its data in
        self.restart = lambda: None
        self.status = lambda: None  # the status of the address, or None when nothing answers
        self.known: list[int] = []  # an error status the first address answered for all of WAIT, which counts as started
        self.notes: list[str] = []  # what the start could not judge, for "Not checked"
        self.stops = False  # the app stopped after a reload, so each load starts it again
        self.volatile: set[str] = set()  # query keys whose value changes when the app starts again
        self.last = ""  # the control pressed last
        self.partial = None  # the rows of the check that is running

    def up(self) -> bool:
        """True when the address answers a page that is no error."""
        code = self.status()
        return code is not None and (code < 400 or code in self.known)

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
                if got.get("method") == "Page.javascriptDialogOpening":  # an open dialog holds every command: leave the page when it asks, dismiss any other
                    answer = {"accept": got["params"]["type"] == "beforeunload"}
                    os.write(self._to, json.dumps({"id": 0, "method": "Page.handleJavaScriptDialog", "params": answer, "sessionId": got["sessionId"]}).encode() + b"\0")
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
    """Start `argv` in `repo` sealed, with `{port}` filled in and an empty folder in `SCREENS_DATA`, and open it in a new Chrome. `app.restart()` starts it again on that folder. Raises AppNotOpened, and leaves nothing running or on disk then."""
    if not argv:
        raise AppNotOpened("no `screenApp` command is named")
    chrome = _chrome()
    base = Path(tempfile.mkdtemp(prefix="screens-"))
    procs: list[subprocess.Popen] = []
    pipe_ends: list[int] = []  # this start's pipe ends, until the App holds them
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
        (base / "data").mkdir()
        env.update(PATH=f"{bin_dir}{os.pathsep}{env.get('PATH', '')}", PORT=str(port), SCREENS_DATA=str(base / "data"))

        known: list[int] = []
        notes: list[str] = []

        def status():
            """The status of the address, a redirect followed only on this computer, or None when nothing answers."""
            url = f"http://127.0.0.1:{port}/"
            for _ in range(5):
                parts = urlsplit(url)
                try:
                    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=2)
                    conn.request("GET", urlunsplit(("", "", parts.path or "/", parts.query, "")))
                    reply = conn.getresponse()
                    code, where = reply.status, reply.getheader("Location")
                    conn.close()
                except (OSError, http.client.HTTPException):
                    return None
                if code not in (301, 302, 303, 307, 308) or not where:
                    return code
                url = urljoin(url, where)
                if urlsplit(url).hostname not in ("127.0.0.1", "localhost"):
                    return code
            return code

        def launch(first=False):
            with open(base / "app.log", "a") as log:
                procs[0:1] = [subprocess.Popen(sealed, cwd=repo, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)]
            end = time.time() + WAIT
            while True:
                if (code := procs[0].poll()) is not None:
                    raise AppNotOpened(f"`{shlex.join(argv)}` exited {code}: {(base / 'app.log').read_text(errors='replace')[-400:].strip()}")
                answer = status()
                if answer is not None and (answer < 400 or answer in known):
                    return
                if time.time() > end:
                    if answer is None or not first:
                        raise AppNotOpened(f"`{shlex.join(argv)}` did not answer a page on port {port} in {WAIT} seconds" + (f", it answered {answer}" if answer else ""))
                    known.append(answer)  # shortcut: an address that never answers a page is taken as started after WAIT, upgrade when an app needs a longer wait
                    notes.append(f"the address answered {answer} for {WAIT} seconds, so the app was opened on that answer and its pages may be errors")
                    return
                time.sleep(0.2)

        launch(True)
        in_r, in_w = os.pipe()   # Chrome reads our commands on fd 3 and answers on fd 4
        out_r, out_w = os.pipe()
        pipe_ends = [in_r, in_w, out_r, out_w]

        def to_fds():
            os.dup2(in_r, 3)
            os.dup2(out_w, 4)

        flags = [chrome, "--headless=new", "--remote-debugging-pipe", f"--user-data-dir={base / 'profile'}", "--use-mock-keychain", "--password-store=basic",
                 "--no-first-run", "--no-default-browser-check", "--proxy-server=http://127.0.0.1:9", "--proxy-bypass-list=127.0.0.1;localhost", "about:blank"]
        procs.append(subprocess.Popen(flags, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, preexec_fn=to_fds, pass_fds=(3, 4), start_new_session=True))
        pipe_ends = [in_w, out_r]
        os.close(in_r)
        os.close(out_w)
        app = App(base, procs, f"http://127.0.0.1:{port}/")
        app._to, app._from = in_w, out_r
        app.restart = lambda: (_stop(procs[:1]), launch())
        app.status, app.known, app.notes = status, known, notes
        target = app.send("Target.createTarget", {"url": "about:blank"}, session="")
        app.session = app.send("Target.attachToTarget", {"targetId": target.get("targetId", ""), "flatten": True}, session="").get("sessionId", "")
        if not app.session:
            raise AppNotOpened("Chrome gave no page to drive")
        app.send("Page.enable")  # so `send` hears a dialog open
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
            for fd in pipe_ends:
                os.close(fd)
            shutil.rmtree(base, ignore_errors=True)
        raise


def _ready(app: App) -> None:
    """Wait until the page is complete and its number of controls has not changed for QUIET seconds, so controls drawn after a fetch are there."""
    end = time.time() + WAIT
    count, since = None, time.time()
    while time.time() < end:
        now = _page(app, f"document.readyState === 'complete' ? {PRESS_JS}(0, false).then(r => r.total) : -1")
        if now != count:
            count, since = now, time.time()
        elif now != -1 and time.time() - since >= QUIET:
            return
        time.sleep(0.1)


def _info(app: App) -> dict:
    return _page(app, f"{PRESS_JS}(0, false)") or {}


def _load(app: App, press: int = -1, path: str = "") -> None:
    """Load the app's PATH again so each press starts from the app's own made-up data, then press control number `press` when it is 0 or more. An app that stops after a reload, or stopped, is started again first."""
    if app.stops:
        app.send("Page.navigate", {"url": "about:blank"})
        app.restart()
    elif app.procs[0].poll() is not None:
        if app.last and (note := f"the app stopped after `{app.last}` was pressed") not in app.notes:
            app.notes.append(note)
        app.restart()
    app.last = ""
    app.send("Page.navigate", {"url": urljoin(app.url, path)})
    _ready(app)
    if press >= 0:
        pressed = _page(app, f"{PRESS_JS}({press}, true)")
        app.last = (pressed.get("control") if isinstance(pressed, dict) else "") or ""
        _ready(app)


def _screen(app: App, screen: str) -> str:
    """The screen's name without the query values that change when the app starts again."""
    path, _, query = screen.partition("?")
    kept = [q for q in query.split("&") if q and q.partition("=")[0] not in app.volatile]
    return path + ("?" + "&".join(kept) if kept else "")


def _blank(app: App, kind: str):
    """The empty rows of check KIND, also kept in app.partial so the rows an interrupted check found are still read."""
    probe = {"probed": 0, "left": 0, "lost": [], "not_checked": []}
    app.partial = {"reload": False, "text": probe, "failure": probe,
                   "press": {"pressed": 0, "unpressed": 0, "left": [], "screens": [], "later": [], "skipped": 0, "notes": [], "effects": [], "dead": [], "errors": []},
                   "layout": {"faults": [], "unreached": [], "sizes": {}, "parts": {}, "popups": {}, "left": 0, "not_checked": []}}[kind]
    return app.partial


def _reload_check(app: App) -> bool:
    """Load, reload, wait RELOAD_WAIT seconds and see whether the app still runs and answers: one that stopped is marked in app.stops, so each later load starts it again. The app is started again,
    and the query values that differ after it are kept in app.volatile. Returns True when the app stopped."""
    _blank(app, "reload")
    _load(app)
    before = _page(app, "location.search") or ""
    app.send("Page.reload")
    _ready(app)
    time.sleep(RELOAD_WAIT)
    app.stops = app.partial = app.procs[0].poll() is not None or not app.up()
    if not app.stops:
        app.restart()
    _load(app)
    was, now = (dict(parse_qsl(q.lstrip("?"), keep_blank_values=True)) for q in (before, _page(app, "location.search") or ""))
    app.volatile = {k for k in was.keys() | now.keys() if was.get(k) != now.get(k)}
    return app.stops


def _page(app: App, expression: str):
    return app.send("Runtime.evaluate", {"expression": expression, "awaitPromise": True, "returnByValue": True}).get("result", {}).get("value")


def _vanished(pressed) -> bool:
    """True when a PRESS_JS press found no control at its place: its reply has no effect, since the list shrank after it was read."""
    return isinstance(pressed, dict) and "effect" not in pressed


def _where(app: App, info: dict) -> str:
    """The name of the screen INFO describes: its path, hash and open dialog."""
    return _screen(app, info.get("screen", "")) + info.get("hash", "") + (f" (dialog {info['dialog']})" if info.get("dialog") else "")


def _walkable(info: dict) -> bool:
    """True when INFO is a page of this computer that is no Chrome error page."""
    return bool(info.get("names") is not None and not info.get("error") and urlsplit(info.get("url", "")).hostname in ("127.0.0.1", "localhost"))


def _put_back(app: App, start: Path) -> None:
    """Stop the app, put the starting SCREENS_DATA back with its folders and file modes, clear the browser's storage and start the app again."""
    _stop(app.procs[:1])
    shutil.rmtree(app.data, ignore_errors=True)
    shutil.copytree(start, app.data, symlinks=True)
    app.send("Storage.clearDataForOrigin", {"origin": app.url.rstrip("/"), "storageTypes": "all"}, session="")
    app.restart()


def _replay(app: App, start: Path, steps: list) -> tuple:
    """Load the first screen and take each of STEPS, (screen, control, which one of that name), checking the screen and the name before each press. A mismatch puts the starting data back
    and tries once more. Returns (the reply of the last press, "") or (None, why the screen or the name was not the one stored)."""
    for attempt in (0, 1):
        _load(app)
        why, pressed = "", None
        for where, name, nth in steps:
            info = _info(app)
            at = [i for i, n in enumerate(info.get("names") or []) if n == name]
            if (now := _where(app, info)) != where:
                why = f"the screen was `{now}`, not `{where}`"
            elif nth >= len(at):
                why = "no control of that name was there"
            if why:
                break
            app.last = name
            pressed = _page(app, f"{PRESS_JS}({at[nth]}, true)")
            _ready(app)
            if _vanished(pressed):
                why = "it was gone when pressed"
                break
        if not why:
            return pressed, ""
        if attempt == 0:
            _put_back(app, start)
            if not any(p.is_file() for p in start.rglob("*")) and NO_FILES not in app.partial["notes"]:
                app.partial["notes"].append(NO_FILES)
    return None, why


def press_controls(app: App, limit: int = WALK_PRESSES, seconds: float = WALK_SECONDS) -> dict:
    """Press the controls of every screen and dialog they open, breadth first, each from a fresh load. Every control of the first screen is pressed, a control of a later screen once for its screen and
    name (a control that newly appears on a screen counts as a later screen's). Each step is stored as the control's name and which one of that name it is, and checked before its press.
    Returns {"pressed", "unpressed", "left", "screens", "later", "skipped", "notes", "effects", "dead", "errors"}: "left" names each control the limits or a mismatch left, with its screen, and "unpressed" counts them;
    "screens" is the first screen's path, "later" the other screens reached, "skipped" counts the controls of a name already pressed on their screen, "effects" each press as {"screen", "control", "effect"},
    "dead" and "errors" each {"screen", "control", "detail"}. A press that unloads the page is a navigation, an effect. A later screen's delete, remove, clear or reset control is pressed only
    when SCREENS_DATA held files at the start, and the starting data is put back after the walk."""
    result = _blank(app, "press")
    end = time.time() + seconds
    _load(app)
    first = _info(app)
    if "names" not in first:
        raise AppNotOpened("Chrome gave no answer from the page")
    _stop(app.procs[:1])
    start = app.base / "start"
    shutil.rmtree(start, ignore_errors=True)
    shutil.copytree(app.data, start, symlinks=True)  # taken with the app stopped, so no write is half done
    app.restart()
    files = any(p.is_file() for p in start.rglob("*"))
    root = _where(app, first)
    result["screens"].append(_screen(app, first["screen"]))
    controls = lambda names, fresh: [(n, names[:i].count(n)) for i, n in enumerate(names) if n in fresh]
    known, pressed_on, queue = {root: set(first["names"])}, set(), [(root, [], controls(first["names"], first["names"]))]
    for key, route, todo in queue:
        for name, nth in todo:
            if route and (key, name) in pressed_on:
                result["skipped"] += 1
            elif route and not files and DESTROYS.search(name):
                result["left"].append(f"{name} on {key} (it may delete data, and the app wrote no SCREENS_DATA files to put back)")
            elif result["pressed"] >= limit or time.time() > end:
                result["left"].append(f"{name} on {key} (limit)")
            else:
                steps = [*route, (key, name, nth)]
                pressed, why = _replay(app, start, steps)
                if why:
                    result["left"].append(f"{name} on {key} ({why})")
                    continue
                pressed_on.add((key, name))
                entry = {"screen": key, "control": name, "detail": ""}
                result["pressed"] += 1
                effect = pressed["effect"] if isinstance(pressed, dict) else "navigation"  # a page that unloaded navigated
                result["effects"].append({**entry, "effect": effect})
                if isinstance(pressed, dict) and pressed["errors"]:
                    result["errors"].append({**entry, "detail": pressed["errors"][0]})
                elif not effect:
                    result["dead"].append(entry)
                after = _info(app)
                if _walkable(after):
                    where = _where(app, after)
                    if where not in known:
                        result["later"].append(where)
                    fresh = set(after["names"]) - known.setdefault(where, set())
                    known[where] |= fresh
                    if fresh:
                        queue.append((where, steps, controls(after["names"], fresh)))
    result["unpressed"] = len(result["left"])
    if files:
        _put_back(app, start)
    return result


def _folder(app: App) -> list[bytes]:
    """What each file in the SCREENS_DATA folder holds."""
    return [p.read_bytes() for p in app.data.rglob("*") if p.is_file()]


def _seen(app: App, marker: str, press: int) -> bool:
    """True when the marker is in the data folder, or on the page loaded again or with control `press` pressed again (its fields, text, storage and cookies)."""
    if any(marker.encode() in held for held in _folder(app)):
        return True
    for number in {-1, press}:
        _load(app, number)
        if marker in _snap(app):
            return True
    return False


def _snap(app: App) -> str:
    return str(_page(app, f"{PROBE_JS}('snap', 0)") or "")


def _leave(app: App, way: str, g: int):
    """Leave form `g` the way `way` says: None when the form has no such way, True when the app warned first, else False."""
    if way == "Cancel":
        if not _page(app, f"{PROBE_JS}('cancel', {g})"):
            return None
    elif way == "Escape":
        for kind in ("keyDown", "keyUp"):
            app.send("Input.dispatchKeyEvent", {"type": kind, "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
    elif way == "a click outside":
        if not (point := _page(app, f"{PROBE_JS}('outside', {g})")):
            return None
        for kind in ("mousePressed", "mouseReleased"):
            app.send("Input.dispatchMouseEvent", {"type": kind, "x": point[0], "y": point[1], "button": "left", "clickCount": 1})
    else:
        if _page(app, f"{PROBE_JS}('warn', 0)"):
            return True
        app.send("Page.navigate", {"url": "about:blank"}) if way == "closing the window" else app.send("Page.reload")
        _ready(app)
    time.sleep(0.3)  # let the app's handlers run
    return bool(_page(app, "window.__asked"))


def _save_lost(app: App, press: int, g: int, marker: str, form: str, not_checked: list) -> str:
    """Where a save of the typed marker is gone, '' when kept or None when the form has no save control: after a reload, or after the app is started again on the same folder."""
    if not _page(app, f"{PROBE_JS}('save', {g})"):
        return None
    time.sleep(0.5)
    if not _seen(app, marker, press):
        return "a reload"
    held = _folder(app)
    if any(marker.encode() in h for h in held):
        return ""
    if not held:
        not_checked.append(f"`{form}` after a restart: the app wrote nothing to SCREENS_DATA")
        return ""
    app.restart()
    return "" if _seen(app, marker, press) else "a restart"


def _forms(app: App, seconds: float = MAX_SECONDS) -> list:
    """Each form once, as (the control pressed to reach it or -1, its number on that page, its {"screen", "form"}). One walk serves both probes: it stops at SECONDS and names
    the controls it did not open in app.untried. The caller loads the page again before it uses a form."""
    if app.forms is None:
        app.forms, done, end = [], set(), time.time() + seconds
        _load(app)
        info = _info(app)
        for press in range(-1, info.get("total", 0)):
            if time.time() > end:
                app.untried = (info.get("names") or [])[max(press, 0):]
                break
            _load(app, press)
            for g, form in enumerate(_page(app, f"{PROBE_JS}('list', 0)") or []):
                form["screen"] = _screen(app, form["screen"])
                if (key := (form["screen"], form["form"])) not in done:  # a form seen in an earlier state is probed once
                    done.add(key)
                    app.forms.append((press, g, form))
    return app.forms


def probe_text_survival(app: App, limit: int = MAX_PROBES, seconds: float = MAX_SECONDS) -> dict:
    """Type a marker into each form (one with a visible text field, in each state the controls open), leave it each of WAYS, then press its save and look again after a reload and a restart.
    Returns {"probed", "left", "lost", "not_checked"}: "left" counts what the limits skipped, "lost" has {"screen", "form", "what"}, "not_checked" says why a restart could not be judged.
    Text is kept when the app warned first or the marker is in the page again, its storage or the SCREENS_DATA folder; a restart is judged only when the app wrote to that folder."""
    result = _blank(app, "text")
    end, marks = time.time() + seconds, itertools.count(1)
    for press, g, form in _forms(app):
        for way in (*WAYS, "save"):
            if result["probed"] >= limit or time.time() > end:
                result["left"] += 1
                continue
            marker = f"screensprobe{next(marks):04d}"
            _load(app, press)
            _page(app, f"{PROBE_JS}('type', {g})")
            app.send("Input.insertText", {"text": marker})
            if way == "save":
                lost = _save_lost(app, press, g, marker, form["form"], result["not_checked"])
                what = f"saved text lost after {lost}"
            else:
                lost = _leave(app, way, g)
                lost = None if lost is None else "" if lost or marker in _snap(app) or _seen(app, marker, press) else way
                what = f"typed text lost on {way}"
            if lost is not None:
                result["probed"] += 1
            if lost:
                result["lost"].append({"screen": form["screen"], "form": form["form"], "what": what})
    return result


@contextlib.contextmanager
def _offline(app: App):
    """The page's connection is cut inside this block."""
    conditions = {"latency": 0, "downloadThroughput": -1, "uploadThroughput": -1}
    app.send("Network.enable")
    app.send("Network.emulateNetworkConditions", {**conditions, "offline": True})
    try:
        yield
    finally:
        app.send("Network.emulateNetworkConditions", {**conditions, "offline": False})


def _grown(path: Path, data: bytes) -> bytes:
    """DATA grown past LARGE bytes: a JSON file by its own rows, so it still parses, any other file by repeating it."""
    try:
        rows = json.loads(data) if path.suffix == ".json" else None
    except ValueError:
        rows = None
    if isinstance(rows, (list, dict)) and rows:
        times = LARGE // len(json.dumps(rows)) + 1
        return json.dumps(rows * times if isinstance(rows, list) else {f"{k}-{i}": v for i in range(times) for k, v in rows.items()}).encode()
    return (data or b"0") * (LARGE // max(len(data), 1) + 1)


def _hard_data(app: App, result: dict) -> None:
    """Open the app on its SCREENS_DATA files damaged, emptied and made very large, one at a time, and name what breaks: a page error, a blank page, an app that stops, cannot start or answers an error, and a file it
    lost with no copy of its bytes in a new or changed file. SQLite scratch files are set aside during each state, and executable files (programs the start command wrote) are left alone. Every file is put back after, and the app started on them."""
    files = {p: p.read_bytes() for p in app.data.rglob("*") if p.is_file()}
    saved = {p: b for p, b in files.items() if not p.stat().st_mode & 0o111}
    data = {p: b for p, b in saved.items() if not p.name.endswith(SCRATCH)}
    if not data:
        result["not_checked"].append("damaged, empty and very large data: the app wrote no data file other than scratch files or programs to SCREENS_DATA, so there is none to change")
        return

    def settle():
        for p in app.data.rglob("*"):
            if p.is_file() and (p not in files or p.name.endswith(SCRATCH)):
                p.unlink()

    changes = {"damaged data": lambda p, b: b"\0{[" + b[:len(b) // 2], "empty data": lambda p, b: b"", "very large data": _grown}
    try:
        for state, change in changes.items():
            _stop(app.procs[:1])
            settle()
            result["probed"] += 1
            changed = {p: change(p, b) for p, b in data.items()}
            for p, b in changed.items():
                p.write_bytes(b)
            try:
                app.restart()
            except AppNotOpened:
                result["lost"].append({"screen": "/", "form": state, "what": "the app did not start"})
                continue
            script = app.send("Page.addScriptToEvaluateOnNewDocument", {"source": ERRORS_JS}).get("identifier")
            app.send("Page.navigate", {"url": app.url})
            _ready(app)
            time.sleep(0.5)
            got = _page(app, f"({{errs: window.__errs || [], blank: {BLANK_JS}}})") or {}
            app.send("Page.removeScriptToEvaluateOnNewDocument", {"identifier": script})
            what = ([f"raised a page error: {got['errs'][0]}"] if got.get("errs") else []) + (["left a blank page"] if got.get("blank") else [])
            if app.procs[0].poll() is not None:
                what.append("stopped")
            elif (code := app.status()) is not None and code >= 400 and code not in app.known:
                what.append(f"answered {code}")
            now = {p: p.read_bytes() for p in app.data.rglob("*") if p.is_file() and not p.stat().st_mode & 0o111}
            fresh = [b for p, b in now.items() if changed.get(p) != b]  # what is new or changed since the app opened
            if state != "empty data" and any(now.get(p) != b and not any(b in f for f in fresh) for p, b in changed.items()):
                what.append("rewrote or removed the data it opened")
            result["lost"] += [{"screen": "/", "form": state, "what": w} for w in what]
    finally:
        _stop(app.procs[:1])
        settle()
        for p, b in saved.items():
            p.write_bytes(b)
        app.restart()


def probe_failure_states(app: App, limit: int = MAX_PROBES, seconds: float = MAX_SECONDS) -> dict:
    """Break the app on purpose. Press each form's save with the connection cut: a save that makes a request and shows nothing and asks nothing is named. Open the app on the SCREENS_DATA files damaged,
    emptied and made very large, and press each control with no connection. Returns {"probed", "left", "lost", "not_checked"} as probe_text_survival does: a "lost" row is {"screen", "form", "what"},
    "form" the data state or `no connection`. A state the app cannot be put into (it wrote no data) is in "not_checked". SCREENS_DATA is as it was after."""
    result = _blank(app, "failure")
    end = time.time() + seconds
    for press, g, form in _forms(app):
        if result["probed"] >= limit or time.time() > end:
            result["left"] += 1
            continue
        _load(app, press)
        _page(app, f"{PROBE_JS}('type', {g})")
        app.send("Input.insertText", {"text": "screensfail"})
        _page(app, f"{PROBE_JS}('net', 0)")
        before = _page(app, f"{PROBE_JS}('seen', 0)")
        with _offline(app):
            if not _page(app, f"{PROBE_JS}('save', {g})"):
                continue
            time.sleep(0.5)
            after = _page(app, f"{PROBE_JS}('seen', 0)")
        result["probed"] += 1
        if after and after[2] and after[:2] == before[:2]:
            result["lost"].append({"screen": form["screen"], "form": form["form"], "what": "a failed save says nothing"})
    _hard_data(app, result)
    _load(app)
    names = _info(app).get("names") or []
    for press in range(len(names)):
        if press >= limit or time.time() > end:
            result["left"] += len(names) - press
            break
        _load(app)
        with _offline(app):
            pressed = _page(app, f"{PRESS_JS}({press}, true)")
            blank = _page(app, BLANK_JS)
        result["probed"] += 1
        if _vanished(pressed):
            result["not_checked"].append(f"`{names[press]}` with no connection: not pressed, no control was there")
        elif isinstance(pressed, dict):
            what = [f"raised a page error: {pressed['errors'][0]}"] if pressed["errors"] else ["left a blank page"] if blank else []
            result["lost"] += [{"screen": _screen(app, pressed["screen"]), "form": "no connection", "what": f"`{pressed['control']}` {w}"} for w in what]
    return result


def _at(app: App, width: int, scheme: str) -> None:
    app.send("Emulation.setDeviceMetricsOverride", {"width": width, "height": 800, "deviceScaleFactor": 1, "mobile": False})
    app.send("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-color-scheme", "value": scheme}]})
    app.send("Emulation.setFocusEmulationEnabled", {"enabled": True})


def _measured(got: dict, width: int, first: bool) -> list[tuple[str, str]]:
    """The (control, what) faults of one LAYOUT_JS measurement at WIDTH. An id used twice does not change with width, so it is named at the first width only."""
    faults = [(", ".join(got["who"]) or "page", f"runs {got['over']} px past the screen edge at {width} wide")] if got["over"] > 0 else []
    return faults + ([(f"#{i}", f"id used {n} times, at {width} wide") for i, n in got["ids"]] if first else [])


def _unreached(app: App):
    """The controls Tab never reaches on the page now, or None when Tab moved no focus."""
    count = _page(app, f"{KEYS_JS}('start')") or 0
    for _ in range(min(count, MAX_PRESSES) + 2):
        for kind in ("rawKeyDown", "keyUp"):
            app.send("Input.dispatchKeyEvent", {"type": kind, "key": "Tab", "code": "Tab", "windowsVirtualKeyCode": 9})
    return _page(app, f"{KEYS_JS}('left')")


def probe_layout(app: App, paths=("/",), seconds: float = MAX_SECONDS) -> dict:
    """Measure each of PATHS at each of WIDTHS in light and dark, then at LOOK the component system. Returns {"faults", "unreached", "sizes", "parts", "popups", "left", "not_checked"}:
    "faults" are {"screen", "control", "what"} for a page past the screen edge or an id used twice (a box that scrolls on its own is not named), "unreached" the same for controls Tab never reaches,
    "sizes" counts font sizes, "parts" counts each look of a button, link or field, "popups" maps each look of a pop-up to the controls that open it, "left" counts the controls past the limit or time
    whose pop-ups were not looked for, "not_checked" says what could not be judged."""
    result = _blank(app, "layout")
    end, seen = time.time() + seconds, {}
    try:
        for path in paths:
            for width, scheme in itertools.product(WIDTHS, ("light", "dark")):
                if time.time() > end:
                    result["not_checked"].append(f"`{path}` at {width} wide in {scheme}: the time ran out")
                    continue
                _at(app, width, scheme)
                _load(app, path=path)
                got = _page(app, LAYOUT_JS)
                if not isinstance(got, dict):
                    raise AppNotOpened("Chrome gave no answer from the page")
                for control, what in _measured(got, width, width == WIDTHS[0]):
                    seen.setdefault((path, control, what), set()).add(scheme)
                if (width, scheme) == LOOK:
                    for k, v in got["sizes"].items():
                        result["sizes"][k] = result["sizes"].get(k, 0) + v
                    for kind, looks in got["parts"].items():
                        held = result["parts"].setdefault(kind, {})
                        for look, v in looks.items():
                            held[look] = held.get(look, 0) + v
                    if (left := _unreached(app)) is None:
                        result["not_checked"].append(f"keyboard on `{path}`: Tab moved no focus")
                    else:
                        result["unreached"] += [{"screen": path, "control": c, "what": "the keyboard cannot reach it"} for c in left]
        _at(app, *LOOK)
        _load(app)
        info = _page(app, f"{PRESS_JS}(0, false)") or {}
        total = info.get("total", 0)
        for press in range(-1, total):
            if press >= MAX_PRESSES:
                result["left"] = total - press
                break
            if time.time() > end:
                result["left"] = total - max(press, 0)
                result["not_checked"].append("pop-ups: the time ran out")
                break
            _load(app, press)
            label = "on load" if press < 0 else info["names"][press]
            for look in (_page(app, LAYOUT_JS) or {}).get("popups", []):
                result["popups"].setdefault(look, [])
                result["popups"][look] += [label] * (label not in result["popups"][look])
    finally:
        app.send("Emulation.clearDeviceMetricsOverride")
        app.send("Emulation.setEmulatedMedia", {"features": []})
    for (path, control, what), schemes in seen.items():
        result["faults"].append({"screen": path, "control": control, "what": what + ("" if len(schemes) == 2 else f", {next(iter(schemes))} mode only")})
    return result


LOOK_FIELDS = ("font size", "color", "background", "corner radius", "border width", "top padding", "left padding", "shadow")  # the parts of a LAYOUT_JS look, in its order


def _differs(looks) -> str:
    """The LOOK_FIELDS that differ between the looks, each a LAYOUT_JS look joined by `|`, such as `color, shadow`."""
    rows = [look.split("|") for look in looks]
    return ", ".join(name for i, name in enumerate(LOOK_FIELDS) if len({r[i] if i < len(r) else "" for r in rows}) > 1)


def _design(look: dict) -> list[str]:
    """What probe_layout measured that a person judges, as lines: the font sizes in use, a kind of part drawn more than one way and pop-ups that differ, each with the fields that differ."""
    lines = []
    if look["sizes"]:
        lines.append("font sizes in use: " + ", ".join(f"{k} x{v}" for k, v in sorted(look["sizes"].items(), key=lambda kv: float(kv[0][:-2]))))
    lines += [f"{kind}s drawn {len(looks)} ways, used {', '.join(str(v) for v in sorted(looks.values(), reverse=True))} times, differing in {_differs(looks)}"
              for kind, looks in look["parts"].items() if len(looks) > 1]
    if len(look["popups"]) > 1:
        lines.append(f"pop-ups differ in {_differs(look['popups'])}, {len(look['popups'])} looks: " + "; ".join(", ".join(f"`{c}`" for c in group) for group in look["popups"].values()))
    return lines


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
        line = next((c for c in clauses if re.match(re.escape(e["control"]) + r"(?!\w)", c, re.I)), None)  # a whole word: Add is not Addresses
        if line is None:
            bare.append(e["control"])
            continue
        claim = next((ok for word, ok in CLAIMS if re.search(word, line, re.I)), None)
        if not e["effect"] or claim and e["effect"] not in claim:
            wrong.append({"screen": e["screen"], "control": e["control"], "what": f"line `{line}`, effect {e['effect'] or 'none'}"})
    return wrong, bare


def audit(repo, bodies=()):
    """The record of a screens audit of REPO: start the app, press every control, check each against the Controls lines of BODIES (story texts) and run the repo's drawing comparison.
    Keys: opened, gap (why not, as a gap line), screens, pressed, left, wrong (rows of screen, control, what), no_line, not_checked, unfinished (each check that did not finish or run, with why; the rows found stay), design (lines to judge, not filed), comparison (a failure's output, or a "did not run" reason, else "")."""
    rec = {"opened": False, "gap": "", "screens": [], "pressed": 0, "left": [], "wrong": [], "no_line": [], "not_checked": [], "unfinished": [], "design": [], "comparison": ""}
    command = app_command(repo)
    if not command:
        likely = detect_command(repo)
        hint = f"name `screenApp` in docs/backlog-config.json on the default branch, likely `{likely}`" if likely else "name `screenApp` in docs/backlog-config.json on the default branch"
        rec["gap"] = gap_line("App not opened: no `screenApp` command is named, so nothing was run", hint)
        return rec
    try:
        _chrome()
    except AppNotOpened as err:
        rec["gap"] = gap_line(str(err), "install Chrome, then run it again")
        return rec
    try:
        app = start_app(repo, command)
    except AppNotOpened as err:
        rec["gap"] = gap_line(str(err), "fix the `screenApp` command or this computer, then run it again")
        return rec
    done, stop = {}, ""
    checks = (("the reload check", "reload", lambda: _reload_check(app)), ("pressing controls", "press", lambda: press_controls(app)),
              ("form exits and saves", "text", lambda: probe_text_survival(app)), ("failure checks", "failure", lambda: probe_failure_states(app)),
              ("layout and pop-ups", "layout", lambda: probe_layout(app, done["press"]["screens"] or ("/",))))
    try:
        for name, kind, run in checks:
            if stop:
                done[kind] = _blank(app, kind)
                rec["unfinished"].append(f"{name}: not run, the app could not be started again")
                continue
            try:
                done[kind] = run()
            except AppNotOpened as err:
                done[kind], stop = app.partial, str(err)
                rec["unfinished"].append(f"{name}: did not finish, {err}")
    finally:
        stop_app(app)
    found, kept, broke, look = (done[k] for k in ("press", "text", "failure", "layout"))
    if app.untried:
        broke["not_checked"].append("forms behind the controls the time limit passed: " + ", ".join(f"`{c}`" for c in app.untried))
    walked = [f"{found['skipped']} controls on later screens skipped, one of the same name was already pressed there"] * bool(found["skipped"]) + found["notes"]
    walked += [f"layout and forms of later screens: {', '.join(f'`{w}`' for w in found['later'])}"] * bool(found["later"])
    skipped = [f"{n} {what} not run (limits)" for n, what in ((kept["left"], "form exits and saves"), (broke["left"], "failure checks"), (look["left"], "pop-up controls")) if n]
    wrong, bare = _wrong_lines(found["effects"], _clauses(bodies))
    drawn = [d for b in bodies if (d := intake.screens(b)[1]["Screens"]) and not intake.NO_SCREEN.match(d)]
    story = "Screens: " + " ".join(drawn).replace(",", " ") if drawn else ""
    rec.update(opened=True, screens=found["screens"] + found["later"], pressed=found["pressed"], left=found["left"], no_line=bare,
               not_checked=kept["not_checked"] + broke["not_checked"] + look["not_checked"] + walked + skipped + [*app.notes], design=_design(look),
               wrong=[{"screen": "/", "control": "page reload", "what": "the app stopped after a reload"}] * done["reload"]
               + [{**d, "what": "did nothing"} for d in found["dead"]] + [{**d, "what": f"raised a page error: {d['detail']}"} for d in found["errors"]] + wrong
               + [{"screen": d["screen"], "control": d["form"], "what": d["what"]} for d in kept["lost"] + broke["lost"]] + look["faults"] + look["unreached"])
    rec["comparison"] = agent_loop.sandbox_check(repo, story) if agent_loop.sandbox_check_command(repo, story) else "did not run: no `sandboxCheck` command is named, or it names no drawing"
    return rec


def table(rec):
    """The record as text: what is wrong first, then each screen reached, control left unpressed and check that did not run."""
    if not rec["opened"]:
        return f"{rec['gap']}\nDid not run: every screen check"
    rows = ["| Screen | Control | What is wrong |", "|---|---|---|"] + [f"| {w['screen']} | `{w['control']}` | {w['what']} |" for w in rec["wrong"]]
    unfinished = rec.get("unfinished") or []
    comparison = rec["comparison"]
    result = "passed" if not comparison else comparison if comparison.startswith("did not run") else f"did not pass: {comparison}"
    return "\n".join([*(rows if rec["wrong"] else [] if unfinished else ["Nothing wrong found."]),
                      *([f"Did not finish: {'; '.join(unfinished)}."] if unfinished else []),
                      f"Screens reached: {', '.join(rec['screens']) or 'none'}. Pressed {rec['pressed']} controls.",
                      f"Left unpressed: {', '.join(f'`{c}`' for c in rec['left']) or 'none'}.",
                      f"No line: {', '.join(f'`{c}`' for c in rec['no_line']) or 'none'}.",
                      "Design to judge, not filed: " + ("; ".join(rec.get("design") or []) or "none") + ".",
                      f"Not checked: {'; '.join(rec.get('not_checked') or []) or 'none'}.",
                      f"Drawing comparison: {result}."])


def main(argv: list[str]) -> int:
    rec = audit(argv[0] if argv else ".")
    print(table(rec))
    return 0 if rec["opened"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
